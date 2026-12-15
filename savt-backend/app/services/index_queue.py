from datetime import datetime, timedelta, timezone
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.bot_reindex_job import BotReindexJob


IndexSource = Literal["document", "faq", "kb_article"]
ACTIVE_STATUSES = ("queued", "running", "retrying")
LEASE_DURATION = timedelta(minutes=2)
MAX_ATTEMPTS = 3


async def enqueue_source(session: AsyncSession, scope: IndexSource, source_id: int) -> None:
    await session.execute(insert(BotReindexJob).values(
        id=uuid4(), index_model=settings.knowledge_index, scope=scope,
        source_id=source_id, status="queued",
    ).on_conflict_do_update(
        index_elements=[BotReindexJob.index_model, BotReindexJob.scope, BotReindexJob.source_id],
        index_where=text("status = 'queued' AND source_id IS NOT NULL"),
        # Keep the queued row locked until the source edit commits.
        set_={"available_at": func.now()},
    ))


def enqueue_reindex(session: AsyncSession, scope: str, force: bool, project_id: int | None) -> UUID:
    job = BotReindexJob(
        id=uuid4(), index_model=settings.knowledge_index, scope=scope,
        force=force, project_id=project_id, status="queued",
    )
    session.add(job)
    return job.id


async def claim_index_job(session: AsyncSession) -> BotReindexJob | None:
    job = BotReindexJob
    expired = (job.status == "running") & (job.heartbeat_at < func.now() - LEASE_DURATION)
    await session.execute(update(job).where(
        job.index_model == settings.knowledge_index, expired, job.attempts >= MAX_ATTEMPTS,
    ).values(status="failed", finished_at=func.now(), lease_token=None))
    claimed = await session.scalar(select(job).where(
        job.index_model == settings.knowledge_index,
        job.attempts < MAX_ATTEMPTS,
        or_(expired, job.status.in_(("queued", "retrying")) & (job.available_at <= func.now())),
    ).order_by(job.available_at, job.created_at, job.id).limit(1).with_for_update(skip_locked=True))
    if claimed is not None:
        claimed.status = "running"
        claimed.attempts += 1
        claimed.heartbeat_at = datetime.now(timezone.utc)
        claimed.lease_token = uuid4()
    await session.commit()
    return claimed


def update_claim(job_id: UUID, token: UUID):
    return update(BotReindexJob).where(
        BotReindexJob.id == job_id, BotReindexJob.status == "running", BotReindexJob.lease_token == token,
    )
