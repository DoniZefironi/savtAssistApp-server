from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict


class BitrixSyncRunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    finished_at: datetime
    last_success_at: datetime | None
    status: Literal["succeeded", "partial", "failed"]
    checked: int
    created: int
    failed: int


class BitrixIntegrationOut(BaseModel):
    webhook_configured: bool
    project_key_configured: bool
    last_run: BitrixSyncRunOut | None = None


class BitrixDealSearchOut(BaseModel):
    deal_id: str
    title: str | None = None
    production_number: str | None = None
    company_name: str | None = None


class BitrixDealCheckOut(BaseModel):
    status: Literal["ready", "linked", "archived", "unavailable", "unrecognized_number", "imported"]
    deal_id: str
    title: str | None = None
    production_number: str | None = None
    project_id: int | None = None


class MqttDiagnosticOut(BaseModel):
    status: Literal["not_configured", "no_data", "stale", "recent"]
    last_register_at: datetime | None
    stale_after_seconds: int
    missing_fields: list[Literal["host", "port", "topic"]]
