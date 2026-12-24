"""Индикация набора текста ("печатает...") для всех участников чата:
трекер с серверным TTL и дебаунсом, публикация в каналы чата и списков чатов,
обратная совместимость с bot.typing, начальный снимок и сброс при разрыве WS/SSE.
"""
import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import WebSocketDisconnect

from app.core.event_bus import event_bus
from app.core.stream_tickets import SCOPE_OPERATOR, SCOPE_USER, issue_ticket
from app.routers import operator_events, user_events
from app.services import realtime_events, typing_service


@pytest.fixture(autouse=True)
def _clean_typing_state():
    typing_service.reset_all()
    yield
    typing_service.reset_all()


@pytest.fixture
def _allow_streams(monkeypatch):
    async def allow(user_id, scope):
        return True

    monkeypatch.setattr(operator_events, "may_stream", allow)
    monkeypatch.setattr(user_events, "may_stream", allow)


def _drain(queue: asyncio.Queue) -> list[dict]:
    items = []
    while not queue.empty():
        items.append(queue.get_nowait())
    return items


async def _until(predicate, timeout=1.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, "условие не выполнилось вовремя"
        await asyncio.sleep(0.005)


# --- publish_chat_typing / publish_bot_typing ---

async def test_publish_chat_typing_reaches_chat_and_both_lists():
    chat_q = await event_bus.subscribe("chat:11")
    op_q = await event_bus.subscribe("operator_chats")
    user_q = await event_bus.subscribe("user_chats:7")
    try:
        await realtime_events.publish_chat_typing(
            11,
            active=True,
            user_id=3,
            sender_name="Оператор Пётр",
            sender_role="operator",
            chat_owner_id=7,
            is_notes=False,
        )
        expected = {
            "type": "chat.typing",
            "chat_id": 11,
            "data": {
                "active": True,
                "user_id": 3,
                "sender_name": "Оператор Пётр",
                "sender_role": "operator",
            },
        }
        assert _drain(chat_q) == [expected]
        assert _drain(op_q) == [expected]
        assert _drain(user_q) == [expected]
    finally:
        await event_bus.unsubscribe("chat:11", chat_q)
        await event_bus.unsubscribe("operator_chats", op_q)
        await event_bus.unsubscribe("user_chats:7", user_q)


async def test_notes_typing_never_leaks_to_operator_chats():
    chat_q = await event_bus.subscribe("chat:12")
    op_q = await event_bus.subscribe("operator_chats")
    user_q = await event_bus.subscribe("user_chats:7")
    try:
        await realtime_events.publish_chat_typing(
            12,
            active=True,
            user_id=7,
            sender_name="Иван",
            sender_role="user",
            chat_owner_id=7,
            is_notes=True,
        )
        assert len(_drain(chat_q)) == 1
        assert _drain(op_q) == []
        assert len(_drain(user_q)) == 1
    finally:
        await event_bus.unsubscribe("chat:12", chat_q)
        await event_bus.unsubscribe("operator_chats", op_q)
        await event_bus.unsubscribe("user_chats:7", user_q)


async def test_publish_bot_typing_emits_legacy_and_unified_events():
    chat_q = await event_bus.subscribe("chat:15")
    op_q = await event_bus.subscribe("operator_chats")
    user_q = await event_bus.subscribe("user_chats:9")
    try:
        await realtime_events.publish_bot_typing(15, True, chat_owner_id=9)
        chat_events = _drain(chat_q)
        assert [e["type"] for e in chat_events] == ["bot.typing", "chat.typing"]
        assert chat_events[0]["data"] == {"active": True, "sender_name": "Ася"}
        assert chat_events[1]["data"] == {
            "active": True, "user_id": None, "sender_name": "Ася", "sender_role": "bot",
        }
        assert [e["type"] for e in _drain(op_q)] == ["chat.typing"]
        assert [e["type"] for e in _drain(user_q)] == ["chat.typing"]
    finally:
        await event_bus.unsubscribe("chat:15", chat_q)
        await event_bus.unsubscribe("operator_chats", op_q)
        await event_bus.unsubscribe("user_chats:9", user_q)


# --- typing_service lifecycle ---

async def test_typing_service_debounces_and_auto_expires():
    chat_q = await event_bus.subscribe("chat:20")
    try:
        await typing_service.set_typing(
            20, 4, "Иван", "user", active=True, chat_owner_id=4, ttl_seconds=0.06,
        )
        # Повторный вызов сразу — дебаунсится, дубль не публикуется
        await typing_service.set_typing(
            20, 4, "Иван", "user", active=True, chat_owner_id=4, ttl_seconds=0.06,
        )
        events = _drain(chat_q)
        assert len(events) == 1 and events[0]["data"]["active"] is True

        # Снимок активных: постороннему видно, самому себе — нет
        assert len(typing_service.active_typing_events(20, exclude_user_id=99)) == 1
        assert typing_service.active_typing_events(20, exclude_user_id=4) == []

        # Через TTL приходит автоматический active=False
        await _until(lambda: not chat_q.empty(), timeout=0.5)
        expired = _drain(chat_q)
        assert len(expired) == 1 and expired[0]["data"]["active"] is False
        assert typing_service.active_typing_events(20) == []
    finally:
        await event_bus.unsubscribe("chat:20", chat_q)


async def test_clear_typing_emits_false_once_and_is_idempotent():
    chat_q = await event_bus.subscribe("chat:21")
    try:
        await typing_service.set_typing(21, 5, "Оператор", "operator", active=True, chat_owner_id=9)
        _drain(chat_q)

        await typing_service.clear_typing(21, 5)
        await typing_service.clear_typing(21, 5)  # повтор — тихо, без дубля

        events = _drain(chat_q)
        assert len(events) == 1 and events[0]["data"]["active"] is False
    finally:
        await event_bus.unsubscribe("chat:21", chat_q)


# --- WS и SSE интеграция ---

_DISCONNECT = object()


class _FakeWebSocket:
    def __init__(self):
        self.sent, self.accepted, self.closed_with = [], False, None
        self._inbox = asyncio.Queue()

    async def accept(self):
        self.accepted = True

    async def send_text(self, text):
        self.sent.append(json.loads(text))

    async def receive_text(self):
        item = await self._inbox.get()
        if item is _DISCONNECT:
            raise WebSocketDisconnect()
        return item

    async def close(self, code=1000):
        self.closed_with = code

    def send_from_client(self, payload: str):
        self._inbox.put_nowait(payload)

    def hang_up(self):
        self._inbox.put_nowait(_DISCONNECT)


async def test_ws_chat_receives_initial_typing_handles_ws_frames_and_clears_on_disconnect(
    monkeypatch, _allow_streams,
):
    async def allow_chat(chat_id, user_id):
        return True

    async def typing_ctx(chat_id, user_id):
        return {
            "sender_name": "Клиент Анна",
            "sender_role": "user",
            "chat_owner_id": user_id,
            "is_notes": False,
            "is_archived": False,
        }

    monkeypatch.setattr(user_events, "check_chat_access", allow_chat)
    monkeypatch.setattr(user_events, "get_chat_typing_context", typing_ctx)

    # Оператор уже печатает до подключения пользователя
    await typing_service.set_typing(30, 2, "Оператор", "operator", active=True, chat_owner_id=10)

    op_q = await event_bus.subscribe("chat:30")
    ws = _FakeWebSocket()
    task = asyncio.create_task(user_events.ws_chat(ws, 30, ticket=issue_ticket(10, SCOPE_USER)))
    try:
        await _until(lambda: len(ws.sent) >= 2)
        assert ws.sent[0] == {"type": "connected"}
        assert ws.sent[1]["type"] == "chat.typing"
        assert ws.sent[1]["data"] == {
            "active": True, "user_id": 2, "sender_name": "Оператор", "sender_role": "operator",
        }

        # Клиент шлёт typing прямо по WS; мусор игнорируется
        ws.send_from_client("not-json")
        ws.send_from_client(json.dumps({"type": "typing", "active": True}))
        await _until(lambda: not op_q.empty())
        ev = op_q.get_nowait()
        assert ev["type"] == "chat.typing" and ev["data"] == {
            "active": True, "user_id": 10, "sender_name": "Клиент Анна", "sender_role": "user",
        }

        # При разрыве WS индикация клиента снимается автоматически
        ws.hang_up()
        await asyncio.wait_for(task, 1)
        await _until(lambda: not op_q.empty())
        stop_ev = op_q.get_nowait()
        assert stop_ev["type"] == "chat.typing" and stop_ev["data"]["active"] is False
        assert stop_ev["data"]["user_id"] == 10
    finally:
        await event_bus.unsubscribe("chat:30", op_q)


async def test_operator_sse_receives_initial_typing_and_clears_own_typing_on_close(
    monkeypatch, _allow_streams,
):
    async def allow_chat(chat_id, user_id):
        return True

    monkeypatch.setattr(operator_events, "check_chat_access", allow_chat)
    await typing_service.set_typing(40, 10, "Клиент", "user", active=True, chat_owner_id=10)
    await typing_service.set_typing(40, 5, "Оператор 5", "operator", active=True, chat_owner_id=10)

    chat_q = await event_bus.subscribe("chat:40")
    request = SimpleNamespace(is_disconnected=lambda: asyncio.sleep(0, result=False))
    response = await operator_events.stream_chat(request, 40, ticket=issue_ticket(5, SCOPE_OPERATOR))
    try:
        first = await response.body_iterator.__anext__()
        second = await response.body_iterator.__anext__()
        assert "event: connected" in first
        # В начальном снимке только клиент (user_id=10), сам оператор 5 исключён
        assert "event: chat.typing" in second and '"user_id": 10' in second
        await response.body_iterator.aclose()

        events = _drain(chat_q)
        assert any(e["type"] == "chat.typing" and e["data"]["user_id"] == 5 and e["data"]["active"] is False for e in events)
    finally:
        await event_bus.unsubscribe("chat:40", chat_q)
