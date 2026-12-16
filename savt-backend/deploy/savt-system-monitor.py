import http.client
import json
import os
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path


SERVICES = ("nginx", "api", "db", "index-worker", "telemetry-proxy", "clamav", "frontend")
FRONTEND_CONTAINER = "savt-assist-frontend"
PROJECT = os.environ.get("SAVT_MONITOR_COMPOSE_PROJECT", "savt-backend")
DESTINATION = Path("/var/lib/savt-system-monitor/status.json")
HISTORY_FILE = DESTINATION.with_name("history.json")
MAX_HISTORY_BYTES = 1_048_576
MAX_SAMPLE_GAP_SECONDS = 120


def docker(*args: str) -> str:
    return subprocess.check_output(
        ["docker", *args], text=True, timeout=8, stderr=subprocess.DEVNULL,
    ).strip()


def service_statuses() -> tuple[list[dict], tuple[str, str] | None]:
    services = {name: {"name": name, "state": "missing"} for name in SERVICES}
    compose_filter = f"label=com.docker.compose.project={PROJECT}"
    backend_format = '{{.ID}} {{.Label "com.docker.compose.service"}}'
    try:
        backend = docker(
            "ps", "-a", "--no-trunc", "--filter", compose_filter,
            "--filter", "label=com.docker.compose.container-number=1", "--format", backend_format,
        )
        frontend = docker("ps", "-aq", "--no-trunc", "--filter", f"name=^/{FRONTEND_CONTAINER}$")
    except (OSError, subprocess.SubprocessError):
        return [{"name": name, "state": "unknown"} for name in SERVICES], None

    targets = {}
    for row in backend.splitlines():
        container_id, _, name = row.partition(" ")
        if name in services and name != "frontend":
            targets[container_id] = name
    if frontend:
        targets[frontend] = "frontend"

    running = {}
    nginx = None
    for container_id, name in targets.items():
        try:
            output = docker("inspect", "--format", "{{json .State}} {{.RestartCount}}", container_id)
            state_json, restarts = output.rsplit(maxsplit=1)
            state = json.loads(state_json)
        except (OSError, subprocess.SubprocessError, ValueError):
            services[name] = {"name": name, "state": "unknown"}
            continue
        services[name] = {
            "name": name,
            "state": state["Status"],
            "health": state.get("Health", {}).get("Status"),
            "restart_count": int(restarts),
            "oom_killed": state["OOMKilled"],
        }
        if state["Running"]:
            running[container_id] = name
            if name == "nginx":
                nginx = (container_id, state["StartedAt"])

    if running:
        try:
            output = docker("stats", "--no-stream", "--no-trunc", "--format", "{{json .}}", *running)
            for line in output.splitlines():
                stats = json.loads(line)
                name = running.get(stats["ID"])
                if name is not None:
                    services[name]["memory_percent"] = float(stats["MemPerc"].removesuffix("%"))
        except (OSError, subprocess.SubprocessError, ValueError):
            pass

    return list(services.values()), nginx


def host_status() -> dict:
    fields = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        name, value = line.split(":", maxsplit=1)
        if name in ("MemTotal", "MemAvailable"):
            fields[name] = int(value.split()[0]) * 1024
    disks = {}
    for name, path in (("system", "/"), ("docker", "/var/lib/docker")):
        try:
            if name == "docker":
                path = docker("info", "--format", "{{.DockerRootDir}}")
            disk = shutil.disk_usage(path)
        except (OSError, subprocess.SubprocessError):
            continue
        disks[name] = {"total_bytes": disk.total, "available_bytes": disk.free}
    return {
        "memory_total_bytes": fields["MemTotal"],
        "memory_available_bytes": fields["MemAvailable"],
        "load_average_1m": os.getloadavg()[0],
        "cpu_count": os.cpu_count(),
        "uptime_seconds": int(float(Path("/proc/uptime").read_text().split()[0])),
        "disks": disks,
    }


def api_health() -> str:
    connection = http.client.HTTPConnection("127.0.0.1", 8080, timeout=3)
    try:
        connection.request("GET", "/backend/health")
        response = connection.getresponse()
        payload = json.loads(response.read(4096))
        if isinstance(payload, dict) and payload.get("app") == "ok" and payload.get("db") is True:
            return "ok" if response.status == 200 else "unavailable"
        if isinstance(payload, dict) and payload.get("db") is False:
            return "database_error"
    except (OSError, http.client.HTTPException, ValueError):
        pass
    finally:
        connection.close()
    return "unavailable"


def nginx_counters(nginx: tuple[str, str] | None) -> dict | None:
    if nginx is None:
        return None
    container_id, started_at = nginx
    try:
        output = docker("exec", container_id, "wget", "-qO-", "http://127.0.0.1:8081/nginx-status")
        active_line, headings, counts, _ = output.splitlines()
        if not active_line.startswith("Active connections:") or headings.split() != [
            "server", "accepts", "handled", "requests",
        ]:
            return None
        _, _, requests = map(int, counts.split())
        # The status request itself is included in both counters.
        return {
            "instance": f"{container_id}/{started_at}",
            "requests": requests,
            "active": max(0, int(active_line.split()[-1]) - 1),
        }
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def cpu_counters() -> dict:
    first_line = Path("/proc/stat").read_text().splitlines()[0]
    fields = [int(value) for value in first_line.split()[1:9]]
    return {
        "boot": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        "total": sum(fields),
        "idle": sum(fields[3:5]),
    }


def read_history() -> dict:
    try:
        with HISTORY_FILE.open("rb") as file:
            data = file.read(MAX_HISTORY_BYTES + 1)
        if len(data) <= MAX_HISTORY_BYTES:
            history = json.loads(data)
            if isinstance(history, dict) and isinstance(history.get("points"), list):
                return history
    except (OSError, ValueError):
        pass
    return {"points": []}


def make_point(at: int, host: dict, counters: dict, previous: dict) -> dict:
    point = {
        "at": at,
        "memory_percent": round(100 * (1 - host["memory_available_bytes"] / host["memory_total_bytes"]), 2),
        "cpu_percent": None,
        "requests": None,
        "request_seconds": None,
        "connections": counters["nginx"]["active"] if counters["nginx"] else None,
    }
    elapsed = at - previous.get("at", at)
    if not 0 < elapsed <= MAX_SAMPLE_GAP_SECONDS:
        return point

    cpu = counters["cpu"]
    old_cpu = previous.get("cpu")
    if old_cpu and cpu["boot"] == old_cpu["boot"]:
        total = cpu["total"] - old_cpu["total"]
        idle = cpu["idle"] - old_cpu["idle"]
        if total > 0 and 0 <= idle <= total:
            point["cpu_percent"] = round(100 * (total - idle) / total, 2)

    nginx = counters["nginx"]
    old_nginx = previous.get("nginx")
    if nginx and old_nginx and nginx["instance"] == old_nginx["instance"]:
        delta = nginx["requests"] - old_nginx["requests"]
        if delta > 0:
            point["requests"] = delta - 1
            point["request_seconds"] = elapsed
    return point


def write_json(destination: Path, payload: dict) -> None:
    with tempfile.NamedTemporaryFile(mode="w", dir=destination.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            json.dump(payload, file, allow_nan=False, separators=(",", ":"))
            file.close()
            temporary.chmod(0o644)
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)


def main() -> None:
    services, nginx = service_statuses()
    now = datetime.now(timezone.utc)
    at = int(now.timestamp())
    host = host_status()
    write_json(DESTINATION, {
        "sampled_at": now.isoformat(),
        "host": host,
        "services": services,
        "api_health": api_health(),
    })
    history = read_history()
    counters = {"at": at, "cpu": cpu_counters(), "nginx": nginx_counters(nginx)}
    point = make_point(at, host, counters, history.get("counters", {}))
    points = [item for item in history["points"] if at - 86400 < item["at"] < at]
    write_json(HISTORY_FILE, {"counters": counters, "points": [*points[-3599:], point]})


if __name__ == "__main__":
    main()
