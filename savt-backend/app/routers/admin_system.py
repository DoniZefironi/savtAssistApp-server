from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import mean
from typing import Literal

from fastapi import APIRouter, Depends, Response
from pydantic import AwareDatetime, BaseModel, ValidationError

from app.core.constants import RoleName
from app.core.dependencies import require_role
from app.models.user import User


router = APIRouter(prefix="/admin/system", tags=["admin: system"])
STATUS_FILE = Path("/run/savt-system-monitor/status.json")
HISTORY_FILE = STATUS_FILE.with_name("history.json")
MAX_STATUS_BYTES = 16_384
MAX_HISTORY_BYTES = 1_048_576
STALE_AFTER = timedelta(seconds=120)
BINS = {"1": 60, "6": 300, "24": 900}


class DiskStatus(BaseModel):
    total_bytes: int
    available_bytes: int


class HostStatus(BaseModel):
    memory_total_bytes: int
    memory_available_bytes: int
    load_average_1m: float
    cpu_count: int | None
    uptime_seconds: int
    disks: dict[Literal["system", "docker"], DiskStatus]


class ServiceStatus(BaseModel):
    name: Literal["nginx", "api", "db", "index-worker", "telemetry-proxy", "clamav", "frontend"]
    state: Literal["running", "created", "exited", "dead", "paused", "restarting", "removing", "missing", "unknown"]
    health: Literal["starting", "healthy", "unhealthy"] | None = None
    restart_count: int | None = None
    oom_killed: bool | None = None
    memory_percent: float | None = None


class SystemSnapshot(BaseModel):
    sampled_at: AwareDatetime
    host: HostStatus
    services: list[ServiceStatus]
    api_health: Literal["ok", "database_error", "unavailable"]


class SystemStatus(BaseModel):
    status: Literal["ok", "stale", "unavailable"]
    snapshot: SystemSnapshot | None = None


class HistorySample(BaseModel):
    at: int
    cpu_percent: float | None
    memory_percent: float | None
    requests: int | None
    request_seconds: int | None
    connections: int | None


class HistoryFile(BaseModel):
    points: list[HistorySample]


class HistoryPoint(BaseModel):
    at: int
    cpu_percent: float | None
    memory_percent: float | None
    requests_per_minute: float | None
    connections: float | None


class SystemHistory(BaseModel):
    points: list[HistoryPoint]
    requests_observed: int | None
    request_seconds: int
    bin_seconds: int


def _bin_average(values: Iterable[float | None]) -> float | None:
    present = [value for value in values if value is not None]
    return round(mean(present), 2) if present else None


@router.get("/history", response_model=SystemHistory)
def get_system_history(
    response: Response,
    hours: Literal["1", "6", "24"] = "1",
    _: User = Depends(require_role(RoleName.SUPERADMIN)),
) -> SystemHistory:
    response.headers["Cache-Control"] = "no-store"
    bin_seconds = BINS[hours]
    empty = SystemHistory(points=[], requests_observed=None, request_seconds=0, bin_seconds=bin_seconds)
    try:
        with HISTORY_FILE.open("rb") as file:
            data = file.read(MAX_HISTORY_BYTES + 1)
        if len(data) > MAX_HISTORY_BYTES:
            return empty
        samples = HistoryFile.model_validate_json(data).points
    except (OSError, ValidationError):
        return empty

    now = int(datetime.now(timezone.utc).timestamp())
    cutoff = now - int(hours) * 3600
    first_bin = cutoff // bin_seconds * bin_seconds
    buckets: dict[int, list[HistorySample]] = {}
    for sample in samples:
        if cutoff < sample.at <= now:
            buckets.setdefault(sample.at // bin_seconds * bin_seconds, []).append(sample)
    if not buckets:
        return empty

    points = []
    requests_observed = request_seconds = 0
    for at in range(first_bin, now + 1, bin_seconds):
        bucket = buckets.get(at, [])
        traffic = [
            (sample.requests, sample.request_seconds) for sample in bucket
            if sample.requests is not None and sample.request_seconds and sample.at - sample.request_seconds >= cutoff
        ]
        requests = sum(count for count, _ in traffic)
        seconds = sum(duration for _, duration in traffic)
        requests_observed += requests
        request_seconds += seconds
        points.append(HistoryPoint(
            at=at,
            cpu_percent=_bin_average(sample.cpu_percent for sample in bucket),
            memory_percent=_bin_average(sample.memory_percent for sample in bucket),
            requests_per_minute=round(requests * 60 / seconds, 2) if seconds else None,
            connections=_bin_average(sample.connections for sample in bucket),
        ))
    return SystemHistory(
        points=points,
        requests_observed=requests_observed if request_seconds else None,
        request_seconds=request_seconds,
        bin_seconds=bin_seconds,
    )


@router.get("/status", response_model=SystemStatus)
def get_system_status(
    response: Response,
    _: User = Depends(require_role(RoleName.SUPERADMIN)),
) -> SystemStatus:
    response.headers["Cache-Control"] = "no-store"
    try:
        with STATUS_FILE.open("rb") as file:
            data = file.read(MAX_STATUS_BYTES + 1)
        if len(data) > MAX_STATUS_BYTES:
            return SystemStatus(status="unavailable")
        snapshot = SystemSnapshot.model_validate_json(data)
    except (OSError, ValidationError):
        return SystemStatus(status="unavailable")

    age = datetime.now(timezone.utc) - snapshot.sampled_at
    current = -STALE_AFTER <= age <= STALE_AFTER
    return SystemStatus(status="ok" if current else "stale", snapshot=snapshot)
