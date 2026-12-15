from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, Index, String, Uuid, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class BotReindexJob(Base):
    __tablename__ = "bot_reindex_jobs"
    __table_args__ = (
        Index("ix_bot_reindex_claim", "index_model", "status", "available_at"),
        Index("ix_bot_reindex_source", "index_model", "scope", "source_id", "created_at"),
        Index(
            "uq_bot_reindex_queued_source", "index_model", "scope", "source_id",
            unique=True, postgresql_where=text("status = 'queued' AND source_id IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    status: Mapped[str] = mapped_column(String(32))
    heartbeat_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    stats: Mapped[dict[str, int] | None] = mapped_column(JSONB)
    index_model: Mapped[str | None] = mapped_column(String(160))
    scope: Mapped[str | None] = mapped_column(String(20))
    source_id: Mapped[int | None]
    project_id: Mapped[int | None]
    force: Mapped[bool] = mapped_column(server_default="false")
    attempts: Mapped[int] = mapped_column(server_default="0")
    lease_token: Mapped[UUID | None] = mapped_column(Uuid)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
