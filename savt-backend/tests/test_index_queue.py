import asyncio
import sys
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings
from app.models.bot_reindex_job import BotReindexJob
from app.services.index_queue import LEASE_DURATION, claim_index_job, enqueue_reindex, enqueue_source, update_claim


@pytest.fixture
def isolated_index_model(monkeypatch):
    model = f"worker-test-{uuid4().hex}"
    monkeypatch.setattr(settings, "embedding_provider", "aiai")
    monkeypatch.setattr(settings, "aiai_embedding_model", model)
    monkeypatch.setenv("EMBEDDING_PROVIDER", "aiai")
    monkeypatch.setenv("AIAI_EMBEDDING_MODEL", model)


async def test_worker_reclaims_abandoned_job_and_fences_old_owner(db_session):
    job_id = enqueue_reindex(db_session, "document", True, 12)
    await db_session.commit()
    first = await claim_index_job(db_session)
    assert first.id == job_id and first.attempts == 1
    old_token = first.lease_token
    assert await claim_index_job(db_session) is None

    await db_session.execute(update(BotReindexJob).where(BotReindexJob.id == job_id).values(
        heartbeat_at=datetime.now(timezone.utc) - LEASE_DURATION - timedelta(seconds=1),
    ))
    await db_session.commit()
    recovered = await claim_index_job(db_session)
    assert (recovered.id, recovered.attempts, recovered.scope, recovered.force, recovered.project_id) == (
        job_id, 2, "document", True, 12,
    )
    assert recovered.lease_token != old_token
    stale_update = await db_session.execute(update_claim(job_id, old_token).values(status="succeeded"))
    assert stale_update.rowcount == 0


async def test_queue_does_not_run_job_under_a_different_embedding_provider(db_session, monkeypatch):
    monkeypatch.setattr(settings, "embedding_provider", "yandex")
    job_id = enqueue_reindex(db_session, "faq", False, None)
    await db_session.commit()
    monkeypatch.setattr(settings, "embedding_provider", "local")
    assert await claim_index_job(db_session) is None
    monkeypatch.setattr(settings, "embedding_provider", "yandex")
    assert (await claim_index_job(db_session)).id == job_id


async def test_worker_skips_queued_job_while_source_edit_is_committing(isolated_index_model):
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    source_id = 2_147_480_015
    try:
        async with sessions() as editor, sessions() as worker:
            await enqueue_source(editor, "faq", source_id)
            await editor.commit()
            await enqueue_source(editor, "faq", source_id)
            assert await claim_index_job(worker) is None
            await editor.commit()
            assert (await claim_index_job(worker)).source_id == source_id
    finally:
        async with sessions() as session:
            await session.execute(delete(BotReindexJob).where(
                BotReindexJob.index_model == settings.knowledge_index,
                BotReindexJob.scope == "faq", BotReindexJob.source_id == source_id,
            ))
            await session.commit()
        await engine.dispose()


async def test_worker_process_drains_a_saved_job(isolated_index_model):
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    process = None
    job_id = None
    try:
        async with sessions() as session:
            job_id = enqueue_reindex(session, "document", False, 2_147_480_016)
            await session.commit()

        process = await asyncio.create_subprocess_exec(sys.executable, "-m", "app.index_worker")
        async with asyncio.timeout(15):
            while True:
                async with sessions() as session:
                    job = await session.get(BotReindexJob, job_id)
                    if job.status == "succeeded":
                        assert job.stats["document"] == 0
                        break
                assert process.returncode is None
                await asyncio.sleep(0.1)
    finally:
        if process is not None and process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=10)
            except TimeoutError:
                process.kill()
                await process.wait()
        if job_id is not None:
            async with sessions() as session:
                await session.execute(delete(BotReindexJob).where(BotReindexJob.id == job_id))
                await session.commit()
        await engine.dispose()
