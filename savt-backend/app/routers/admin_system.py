from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, Response
from pydantic import AwareDatetime, BaseModel, ValidationError

from app.core.constants import RoleName
from app.core.dependencies import require_role
from app.models.user import User


router = APIRouter(prefix="/admin/system", tags=["admin: system"])
STATUS_FILE = Path("/run/savt-system-monitor/status.json")
MAX_STATUS_BYTES = 16_384
STALE_AFTER = timedelta(seconds=120)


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
