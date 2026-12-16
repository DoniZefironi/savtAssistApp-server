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


def docker(*args: str) -> str:
    return subprocess.check_output(
        ["docker", *args], text=True, timeout=8, stderr=subprocess.DEVNULL,
    ).strip()


def service_statuses() -> list[dict]:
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
        return [{"name": name, "state": "unknown"} for name in SERVICES]

    targets = {}
    for row in backend.splitlines():
        container_id, _, name = row.partition(" ")
        if name in services and name != "frontend":
            targets[container_id] = name
    if frontend:
        targets[frontend] = "frontend"

    running = {}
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

    return list(services.values())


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


def write_status(status: dict) -> None:
    with tempfile.NamedTemporaryFile(mode="w", dir=DESTINATION.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            json.dump(status, file, allow_nan=False)
            file.close()
            temporary.chmod(0o644)
            temporary.replace(DESTINATION)
        finally:
            temporary.unlink(missing_ok=True)


def main() -> None:
    write_status({
        "sampled_at": datetime.now(timezone.utc).isoformat(),
        "host": host_status(),
        "services": service_statuses(),
        "api_health": api_health(),
    })


if __name__ == "__main__":
    main()
