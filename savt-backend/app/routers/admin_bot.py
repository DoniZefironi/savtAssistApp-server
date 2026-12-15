from datetime import datetime, timezone
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.constants import RoleName
from app.core.dependencies import get_session, require_role
from app.models.bot_reindex_job import BotReindexJob
from app.models.document import Document
from app.models.embedding import Embedding
from app.models.faq_entry import FaqEntry
from app.models.kbarticle import KbArticle
from app.models.user import User
from app.services.bot_indexer import prune_orphaned
from app.services.index_queue import ACTIVE_STATUSES, LEASE_DURATION, enqueue_reindex

router = APIRouter(prefix="/admin/bot", tags=["admin: bot"])

# force=true на заметном объёме данных — это десятки/сотни синхронных вызовов
# Yandex API (эмбеддинги), запросто дольше proxy_read_timeout в nginx (504).
# Поэтому считаем в фоне и сразу отдаём ID задачи.
@router.post("/reindex", status_code=status.HTTP_202_ACCEPTED)
async def reindex(
    force: bool = Query(False, description="true — переиндексировать всё, false — только новое"),
    scope: str = Query(
        "all", pattern="^(all|faq|kb_article|document)$",
        description="что переиндексировать: all/faq/kb_article/document",
    ),
    project_id: int | None = Query(
        None, gt=0,
        description="только документы этого проекта (и его дочерних/ШУ) — имеет смысл только со scope=document или all",
    ),
    _: User = Depends(require_role(RoleName.ADMIN)),
    session: AsyncSession = Depends(get_session),
):
    job_id = enqueue_reindex(session, scope, force, project_id)
    await session.commit()
    return {"status": "started", "job_id": job_id, "message": "Индексация поставлена в очередь"}


@router.get("/reindex/{job_id}")
async def reindex_status(
    job_id: UUID,
    response: Response,
    _: User = Depends(require_role(RoleName.ADMIN)),
    session: AsyncSession = Depends(get_session),
):
    run = await session.get(BotReindexJob, job_id, populate_existing=True)
    if run is None:
        raise HTTPException(404, "Задача индексации не найдена")
    cutoff = datetime.now(timezone.utc) - LEASE_DURATION
    if run.index_model is None and run.status == "running" and run.heartbeat_at < cutoff:
        await session.execute(
            update(BotReindexJob).where(
                BotReindexJob.id == job_id, BotReindexJob.index_model.is_(None),
                BotReindexJob.status == "running", BotReindexJob.heartbeat_at < cutoff,
            ).values(status="failed", finished_at=func.now())
        )
        await session.commit()
        await session.refresh(run)
    response.headers["Cache-Control"] = "no-store"
    return {
        "job_id": job_id, "status": "running" if run.status in ACTIVE_STATUSES else run.status,
        "finished_at": run.finished_at, "stats": run.stats,
    }


_SOURCE_MODELS = {"faq": FaqEntry, "kb_article": KbArticle, "document": Document}


@router.get("/index-status/{source_type}/{source_id}")
async def source_index_status(
    source_type: Literal["faq", "kb_article", "document"],
    source_id: int,
    response: Response,
    _: User = Depends(require_role(RoleName.ADMIN, RoleName.OPERATOR)),
    session: AsyncSession = Depends(get_session),
):
    source = await session.get(_SOURCE_MODELS[source_type], source_id)
    if source is None:
        raise HTTPException(404, "Материал не найден")
    response.headers["Cache-Control"] = "no-store"
    index_model = settings.knowledge_index
    if isinstance(source, Document) and source.is_internal:
        return {"status": "excluded", "index_model": index_model, "chunk_count": 0}
    run = await session.scalar(select(BotReindexJob).where(
        BotReindexJob.index_model == index_model,
        BotReindexJob.scope == source_type, BotReindexJob.source_id == source_id,
    ).order_by(BotReindexJob.created_at.desc(), BotReindexJob.id.desc()).limit(1))
    vector = Embedding.embedding_e5 if settings.effective_embedding_provider == "local" else Embedding.embedding
    count, partial, last_embedding = (await session.execute(
        select(func.count(), func.count().filter(Embedding.meta["extraction_failed"].as_boolean()),
               func.max(Embedding.created_at))
        .select_from(Embedding)
        .where(
            Embedding.source_type == source_type, Embedding.source_id == source_id,
            Embedding.index_model == index_model, vector.is_not(None),
        )
    )).one()
    if run and run.status in ACTIVE_STATUSES:
        source_status = "running"
    elif run and run.status == "failed" and (
        last_embedding is None or run.finished_at is None or last_embedding <= run.finished_at
    ):
        source_status = "failed"
    elif count:
        source_status = "partial" if partial else "ready"
    else:
        source_status = "empty" if run else "unknown"
    return {"status": source_status, "index_model": index_model, "chunk_count": count}


# Удалить embeddings, чей источник (FAQ/статья КБ/документ) больше не существует
# — например, после удаления категории (каскадно сносит статьи в обход
# сервисного delete(), который обычно чистит embeddings сам)
@router.post("/prune")
async def prune(
    _: User = Depends(require_role(RoleName.ADMIN)),
    session: AsyncSession = Depends(get_session),
):
    stats = await prune_orphaned(session)
    return {"status": "ok", "removed": stats}
