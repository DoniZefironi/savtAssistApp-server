import asyncio
from datetime import datetime
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.models.audit_log import AuditLog
from app.repositories.audit import AuditRepository
from app.schemas.audit import AuditLogOut
from app.schemas.pagination import PageOut, make_page

_AUDIT_EVENT_FLAG = "_emit_audit_created"


# Автоматическая публикация audit.created после успешного commit любой
# транзакции, добавившей хотя бы одну запись AuditLog (через AuditLogger или
# напрямую через session.add(AuditLog(...))). На rollback флаг сбрасывается,
# а при пачке записей в одном коммите уходит ровно одно событие.
@event.listens_for(Session, "after_flush")
def _mark_audit_created(session: Session, _flush_context) -> None:
    if any(isinstance(obj, AuditLog) for obj in session.new):
        session.info[_AUDIT_EVENT_FLAG] = True


@event.listens_for(Session, "after_soft_rollback")
def _clear_audit_flag(session: Session, _previous_transaction) -> None:
    session.info.pop(_AUDIT_EVENT_FLAG, None)


@event.listens_for(Session, "after_commit")
def _publish_audit_after_commit(session: Session) -> None:
    if not session.info.pop(_AUDIT_EVENT_FLAG, False):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    from app.services.realtime_events import publish_audit_created
    loop.create_task(publish_audit_created())


class AuditLogger:
    """Лёгкий хелпер — просто добавляет запись в сессию без commit."""

    def __init__(self, session: AsyncSession):
        self.session = session

    def log(
        self,
        action: str,
        entity_type: str,
        entity_id: int | None = None,
        actor_id: int | None = None,
        actor_role: str | None = None,
        payload: dict | None = None,
    ) -> None:
        self.session.add(AuditLog(
            actor_id=actor_id,
            actor_role=actor_role,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            payload=payload or {},
        ))


class AuditService:
    def __init__(self, session: AsyncSession):
        self.repo = AuditRepository(session)

    async def list_logs(
        self,
        actor_id: int | None,
        actor_role: str | None,
        action: str | None,
        entity_type: str | None,
        entity_id: int | None,
        search: str | None,
        search_in: str,
        date_from: datetime | None,
        date_to: datetime | None,
        sort_by: str,
        sort_order: str,
        page: int,
        size: int,
    ) -> PageOut[AuditLogOut]:
        rows, total = await self.repo.list_logs(
            actor_id=actor_id,
            actor_role=actor_role,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            search=search,
            search_in=search_in,
            date_from=date_from,
            date_to=date_to,
            sort_by=sort_by,
            sort_order=sort_order,
            offset=(page - 1) * size,
            limit=size,
        )
        items = [
            AuditLogOut(
                id=log.id,
                actor_id=log.actor_id,
                actor_role=log.actor_role,
                actor_name=actor_name,
                action=log.action,
                entity_type=log.entity_type,
                entity_id=log.entity_id,
                payload=log.payload,
                created_at=log.created_at,
            )
            for log, actor_name in rows
        ]
        return make_page(items, total, page, size)
