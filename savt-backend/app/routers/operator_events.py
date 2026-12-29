import asyncio
import json
import time

from collections.abc import Awaitable, Callable

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app.core.constants import RoleName
from app.core.dependencies import require_role
from app.core.event_bus import event_bus
from app.core.exceptions import AuthenticationError, PermissionDeniedError
from app.core.stream_access import RECHECK_SECONDS, get_stream_staff_role, may_stream
from app.core.stream_tickets import (
    SCOPE_OPERATOR,
    TICKET_TTL_SECONDS,
    consume_ticket,
    issue_ticket,
)
from app.models.user import User
from app.services import typing_service
from app.services.chat_service import check_chat_access, is_bot_thinking
from app.services.realtime_events import (
    ADMIN_AUDIT_CHANNEL,
    ADMIN_UPDATES_CHANNEL,
    admin_notifications_channel,
)

router = APIRouter(prefix="/operator/events", tags=["operator: realtime"])

# Пинг держит соединение живым сквозь nginx/браузер, пока нет реальных событий.
# Меньше proxy_read_timeout из nginx.conf, чтобы прокси не считал апстрим мёртвым.
_HEARTBEAT_SECONDS = 20

_SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    # nginx: не буферизовать ответ (см. также proxy_buffering off в nginx.conf)
    "X-Accel-Buffering": "no",
}


class StreamTicketOut(BaseModel):
    ticket: str
    expires_in: int


# Тикет для подключения к SSE — EventSource не умеет слать Bearer-заголовок,
# поэтому сначала получаем короткоживущий тикет обычным REST-запросом. Валиден
# многократно в пределах TTL (см. stream_tickets.py) — это нужно, чтобы
# автопереподключение браузерного EventSource тем же URL не ловило 401.
@router.post("/ticket", response_model=StreamTicketOut)
async def create_stream_ticket(
    operator: User = Depends(require_role(RoleName.OPERATOR, RoleName.ADMIN)),
):
    ticket = issue_ticket(operator.id, SCOPE_OPERATOR)
    return StreamTicketOut(ticket=ticket, expires_in=TICKET_TTL_SECONDS)


async def _authenticate(ticket: str) -> int:
    user_id = consume_ticket(ticket, SCOPE_OPERATOR)
    # Тикет — это «кто был оператором пять минут назад»: разжалованный или заблокированный
    # не должен открывать поток, пока тикет не истёк
    if user_id is None or not await may_stream(user_id, SCOPE_OPERATOR):
        raise AuthenticationError("Тикет недействителен или истёк")
    return user_id


def _format_event(event: dict) -> str:
    return f"event: {event.get('type', 'message')}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"


async def _sse_stream(
    request: Request,
    channel: str,
    user_id: int,
    *,
    initial_events: list[dict] | None = None,
    on_disconnect: Callable[[], Awaitable[None]] | None = None,
):
    queue = await event_bus.subscribe(channel, user_id=user_id)
    last_check = time.monotonic()
    try:
        yield _format_event({"type": "connected"})
        for init_event in initial_events or ():
            yield _format_event(init_event)
        while True:
            if await request.is_disconnected():
                break
            # Соединение живёт часами, а права могли отозвать: раз в минуту сверяемся с базой
            if time.monotonic() - last_check >= RECHECK_SECONDS:
                last_check = time.monotonic()
                if not await may_stream(user_id, SCOPE_OPERATOR):
                    break
            try:
                event = await asyncio.wait_for(queue.get(), timeout=_HEARTBEAT_SECONDS)
                yield _format_event(event)
            except asyncio.TimeoutError:
                yield ": ping\n\n"
    finally:
        await event_bus.unsubscribe(channel, queue)
        if on_disconnect is not None:
            await on_disconnect()


# Список чатов оператора — замена поллинга GET /operator/chats
@router.get("/chats")
async def stream_operator_chats(request: Request, ticket: str = Query(...)):
    user_id = await _authenticate(ticket)
    return StreamingResponse(
        _sse_stream(request, "operator_chats", user_id),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )


# Открытый чат — замена поллинга GET /operator/chats/{chat_id}/messages
@router.get("/chats/{chat_id}")
async def stream_chat(request: Request, chat_id: int, ticket: str = Query(...)):
    user_id = await _authenticate(ticket)
    # Тикет говорит только "кто", но не "к какому чату" — доступ проверяем на
    # каждое подключение. Личные заметки ("notes") закрыты и от операторов —
    # см. ChatService._get_chat_or_403.
    if not await check_chat_access(chat_id, user_id):
        raise PermissionDeniedError("Нет доступа к этому чату")
    initial: list[dict] = []
    if is_bot_thinking(chat_id):
        initial.append({"type": "bot.typing", "chat_id": chat_id, "data": {"active": True, "sender_name": "Ася"}})
        initial.append({
            "type": "chat.typing",
            "chat_id": chat_id,
            "data": {"active": True, "user_id": None, "sender_name": "Ася", "sender_role": "bot"},
        })
    initial.extend(typing_service.active_typing_events(chat_id, exclude_user_id=user_id))

    async def _on_disconnect() -> None:
        await typing_service.clear_typing(chat_id, user_id)

    return StreamingResponse(
        _sse_stream(
            request,
            f"chat:{chat_id}",
            user_id,
            initial_events=initial or None,
            on_disconnect=_on_disconnect,
        ),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )


# Телеметрия открытого ШУ — замена поллинга GET /admin/cabinets/{id}/telemetry,
# пока карточка ШУ открыта в панели. В отличие от чата — без проверки доступа
# к конкретному ШУ: оператор/админ видит телеметрию любого (тот же принцип,
# что и у самого REST-эндпоинта, см. UserTelemetryService.get_current_state_admin)
@router.get("/cabinets/{cabinet_id}/telemetry")
async def stream_cabinet_telemetry(request: Request, cabinet_id: int, ticket: str = Query(...)):
    user_id = await _authenticate(ticket)
    return StreamingResponse(
        _sse_stream(request, f"cabinet_telemetry:{cabinet_id}", user_id),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )


async def _updates_sse_stream(request: Request, user_id: int, initial_role: str):
    role_name: str | None = initial_role
    channels: list[str] = [ADMIN_UPDATES_CHANNEL, admin_notifications_channel(user_id)]
    if role_name == RoleName.SUPERADMIN:
        channels.append(ADMIN_AUDIT_CHANNEL)

    queue = await event_bus.subscribe_many(channels, user_id=user_id)
    last_check = time.monotonic()
    try:
        yield _format_event({"type": "connected"})
        while True:
            if await request.is_disconnected():
                break
            if time.monotonic() - last_check >= RECHECK_SECONDS:
                last_check = time.monotonic()
                new_role = await get_stream_staff_role(user_id)
                if new_role is None:
                    break
                if role_name == RoleName.SUPERADMIN and new_role != RoleName.SUPERADMIN:
                    await event_bus.unsubscribe(ADMIN_AUDIT_CHANNEL, queue)
                    channels = [ch for ch in channels if ch != ADMIN_AUDIT_CHANNEL]
                elif role_name != RoleName.SUPERADMIN and new_role == RoleName.SUPERADMIN:
                    await event_bus.add_channel(ADMIN_AUDIT_CHANNEL, queue, user_id=user_id)
                    channels.append(ADMIN_AUDIT_CHANNEL)
                role_name = new_role
            try:
                event = await asyncio.wait_for(queue.get(), timeout=_HEARTBEAT_SECONDS)
            except asyncio.TimeoutError:
                yield ": ping\n\n"
                continue
            event_type = event.get("type")
            if event_type == "audit.created" and role_name != RoleName.SUPERADMIN:
                continue
            if event_type == "notification.changed" and event.get("data", {}).get("user_id") != user_id:
                continue
            yield _format_event(event)
    finally:
        await event_bus.unsubscribe_many(channels, queue)


# Единый SSE-поток обновлений всех разделов админ-/операторской панели
# (проекты, ШУ, документы, фото, заявки, рекламации, пользователи, БЗ, ЧаВо,
# теги, карта регистров, настройки рассылок, персональные уведомления и аудит
# для superadmin). Лёгкий сигнал для точечной инвалидации кэша без F5 и поллинга.
@router.get("/updates")
async def stream_admin_updates(request: Request, ticket: str = Query(...)):
    user_id = consume_ticket(ticket, SCOPE_OPERATOR)
    role_name = await get_stream_staff_role(user_id) if user_id is not None else None
    if user_id is None or role_name is None:
        raise AuthenticationError("Тикет недействителен или истёк")
    return StreamingResponse(
        _updates_sse_stream(request, user_id, role_name),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )
