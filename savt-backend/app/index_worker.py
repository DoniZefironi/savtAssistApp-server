import asyncio
import json
import logging
import signal
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import func, text

from app.database import AsyncSessionLocal, engine
from app.models.bot_reindex_job import BotReindexJob
from app.models.document import Document
from app.models.faq_entry import FaqEntry
from app.models.kbarticle import KbArticle
from app.services import bot_indexer
from app.services.index_queue import MAX_ATTEMPTS, claim_index_job, update_claim


_log = logging.getLogger(__name__)
_POLL_SECONDS = 3
_HEARTBEAT_SECONDS = 20
_RETRY_SECONDS = 30


async def _heartbeat(job_id: UUID, token: UUID) -> None:
    while True:
        await asyncio.sleep(_HEARTBEAT_SECONDS)
        async with AsyncSessionLocal() as session:
            result = await session.execute(update_claim(job_id, token).values(heartbeat_at=func.now()))
            await session.commit()
        if not result.rowcount:
            return


async def _index(job: BotReindexJob) -> None:
    async with AsyncSessionLocal() as session:
        stats = None
        source = None
        if job.source_id is None:
            stats = await bot_indexer.reindex_all(
                session, force=job.force, scope=job.scope, project_id=job.project_id, retry_failed=True,
            )
        else:
            model, index = {
                "document": (Document, bot_indexer.index_document),
                "faq": (FaqEntry, bot_indexer.index_faq_entry),
                "kb_article": (KbArticle, bot_indexer.index_kb_article),
            }[job.scope]
            source = await session.get(model, job.source_id)
            if source is not None:
                await index(session, source)

        result = await session.execute(update_claim(job.id, job.lease_token).values(
            status="completed_with_errors" if stats and stats.get("failed") else "succeeded",
            finished_at=datetime.now(timezone.utc), stats=stats, lease_token=None,
        ))
        if result.rowcount:
            await session.commit()
            _log.info("Задача индексации %s (%s) завершена, статистика=%s", job.id, job.scope, stats)
            await _notify_index_completed(session, job, source)
        else:
            await session.rollback()


async def _notify_index_completed(session, job: BotReindexJob, source) -> None:
    """Сигнализирует процессу api через Postgres NOTIFY о завершении индексации,
    чтобы SSE-поток /operator/events/updates обновил статус индексации в админке."""
    event: dict | None = None
    if job.scope == "document":
        event = {
            "type": "documents.changed",
            "data": {
                "document_id": source.id if source is not None else job.source_id,
                "cabinet_id": getattr(source, "cabinet_id", None) if source is not None else None,
                "project_id": getattr(source, "project_id", None) if source is not None else job.project_id,
            },
        }
    elif job.scope == "kb_article":
        event = {"type": "kb.changed", "data": {"article_id": job.source_id}}
    elif job.scope == "faq":
        event = {"type": "faq.changed", "data": {}}
    elif job.scope is None:
        event = {
            "type": "documents.changed",
            "data": {"document_id": None, "cabinet_id": None, "project_id": job.project_id},
        }
    if event is None:
        return
    try:
        await session.execute(
            text("SELECT pg_notify('admin_updates', :payload)"),
            {"payload": json.dumps(event, ensure_ascii=False)},
        )
        await session.commit()
    except Exception:
        _log.warning("Не удалось отправить pg_notify после индексации %s", job.id, exc_info=True)


async def _record_failure(job: BotReindexJob) -> None:
    retry = job.attempts < MAX_ATTEMPTS
    async with AsyncSessionLocal() as session:
        await session.execute(update_claim(job.id, job.lease_token).values(
            status="retrying" if retry else "failed",
            lease_token=None,
            available_at=func.now() + timedelta(seconds=_RETRY_SECONDS * job.attempts),
            finished_at=None if retry else datetime.now(timezone.utc),
        ))
        await session.commit()


async def process_next_job() -> bool:
    async with AsyncSessionLocal() as session:
        job = await claim_index_job(session)
    if job is None:
        return False

    heartbeat = asyncio.create_task(_heartbeat(job.id, job.lease_token))
    work = asyncio.create_task(_index(job))
    try:
        finished, _ = await asyncio.wait((work, heartbeat), return_when=asyncio.FIRST_COMPLETED)
        if work in finished:
            await work
        else:
            await heartbeat
            _log.warning("Индексация %s больше не закреплена за этим воркером", job.id)
    except Exception:
        work.cancel()
        await asyncio.gather(work, return_exceptions=True)
        _log.exception("Ошибка индексации %s, попытка %s", job.id, job.attempts)
        await _record_failure(job)
    finally:
        heartbeat.cancel()
        work.cancel()
        await asyncio.gather(heartbeat, work, return_exceptions=True)
    return True


async def main() -> None:
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    signal.signal(signal.SIGTERM, lambda *_: loop.call_soon_threadsafe(stopped.set))
    _log.info("Воркер индексации запущен")
    try:
        while not stopped.is_set():
            try:
                if await process_next_job():
                    continue
            except Exception:
                _log.exception("Не удалось обработать очередь индексации")
            with suppress(TimeoutError):
                await asyncio.wait_for(stopped.wait(), timeout=_POLL_SECONDS)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
