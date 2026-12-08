import logging
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.background import spawn
from app.core.constants import RoleName
from app.core.dependencies import get_session, require_role
from app.database import AsyncSessionLocal
from app.models.document import Document
from app.models.embedding import Embedding
from app.models.faq_entry import FaqEntry
from app.models.kbarticle import KbArticle
from app.models.user import User
from app.services import indexing_status
from app.services.bot_indexer import prune_orphaned, reindex_all

router = APIRouter(prefix="/admin/bot", tags=["admin: bot"])

_log = logging.getLogger(__name__)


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
):
    job_id = uuid4()
    run = indexing_status.begin(job_id)

    async def _task():
        try:
            with indexing_status.track(job_id, run):
                async with AsyncSessionLocal() as session:
                    stats = await reindex_all(session, force=force, scope=scope, project_id=project_id)
                run.stats = stats
                run.status = "completed_with_errors" if stats.get("failed") else "succeeded"
                _log.info(
                    "Переиндексация завершена (force=%s, scope=%s, project_id=%s): %s",
                    force, scope, project_id, stats,
                )
        except Exception:
            _log.exception("Переиндексация (force=%s, scope=%s, project_id=%s) не удалась", force, scope, project_id)
    spawn(_task())
    return {"status": "started", "job_id": job_id, "message": "Индексация запущена в фоне"}


@router.get("/reindex/{job_id}")
async def reindex_status(
    job_id: UUID,
    response: Response,
    _: User = Depends(require_role(RoleName.ADMIN)),
):
    run = indexing_status.get(job_id)
    if run is None:
        raise HTTPException(404, "Задача индексации не найдена")
    response.headers["Cache-Control"] = "no-store"
    return {
        "job_id": job_id, "status": run.status,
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
    run = indexing_status.get((index_model, source_type, source_id))
    run_status = run.status if run else "unknown"
    vector = Embedding.embedding_e5 if settings.effective_embedding_provider == "local" else Embedding.embedding
    count, partial = (await session.execute(
        select(func.count(), func.count().filter(Embedding.meta["extraction_failed"].as_boolean()))
        .select_from(Embedding)
        .where(
            Embedding.source_type == source_type, Embedding.source_id == source_id,
            Embedding.index_model == index_model, vector.is_not(None),
        )
    )).one()
    if run_status != "succeeded":
        source_status = run_status
    elif not count:
        source_status = "empty"
    else:
        source_status = "partial" if partial else "ready"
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
