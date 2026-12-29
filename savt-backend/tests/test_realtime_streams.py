"""Потоки событий: SSE для панели оператора и WebSocket для мобильного приложения.
Билеты и права проверяются через HTTP, а сами потоки — напрямую вызовом обработчика
в том же цикле событий (бесконечный поток через ASGI-клиент не дочитать): так видно
и приветствие, и доставку события подписчику, и пинг, и отписку при отключении."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import WebSocketDisconnect

from app.core.event_bus import event_bus
from app.core.exceptions import AuthenticationError, PermissionDeniedError
from app.core.security import create_access_token
from app.core.stream_tickets import SCOPE_OPERATOR, SCOPE_USER, issue_ticket
from app.routers import operator_events, user_events
from app.services import realtime_events


def _auth(user, role):
    return {"Authorization": f"Bearer {create_access_token(user_id=user.id, role=role)}"}


@pytest.fixture(autouse=True)
def streaming_allowed(monkeypatch):
    """Тикеты тут выдаются несуществующим пользователям, а настоящая проверка прав по базе
    проверяется отдельно (см. конец файла); по умолчанию поток разрешён."""
    state = SimpleNamespace(allowed=True, role="operator", calls=[])

    async def may_stream(user_id, scope):
        state.calls.append((user_id, scope))
        return state.allowed

    async def get_stream_staff_role(user_id):
        state.calls.append((user_id, SCOPE_OPERATOR))
        return state.role if state.allowed else None

    monkeypatch.setattr(operator_events, "may_stream", may_stream)
    monkeypatch.setattr(operator_events, "get_stream_staff_role", get_stream_staff_role)
    monkeypatch.setattr(user_events, "may_stream", may_stream)
    return state


async def _until(predicate, timeout=1.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, "условие не выполнилось вовремя"
        await asyncio.sleep(0.005)


def _subscribers(channel):
    return len(event_bus._subscribers.get(channel, ()))


# --- билеты и доступ по HTTP ---

async def test_each_kind_of_user_gets_a_ticket_of_its_own_scope(api, make_user):
    client, operator = await make_user(), await make_user("operator")

    user_ticket = await api.post("/user-events/ticket", headers=_auth(client, "user"))
    operator_ticket = await api.post("/operator/events/ticket", headers=_auth(operator, "operator"))
    forbidden = await api.post("/operator/events/ticket", headers=_auth(client, "user"))

    assert user_ticket.status_code == 200 and user_ticket.json()["expires_in"] > 0
    assert operator_ticket.status_code == 200 and forbidden.status_code == 403


@pytest.mark.parametrize("path", [
    "/operator/events/chats",
    "/operator/events/chats/1",
    "/operator/events/cabinets/1/telemetry",
    "/operator/events/updates",
])
async def test_operator_streams_reject_a_foreign_scope_ticket(api, path):
    user_ticket = issue_ticket(1, SCOPE_USER)

    assert (await api.get(path, params={"ticket": user_ticket})).status_code == 401
    assert (await api.get(path, params={"ticket": "не-билет"})).status_code == 401
    assert (await api.get(path)).status_code == 422   # без билета запрос даже не разбирается


# --- конверты событий ---

async def test_publishers_use_the_expected_channels():
    queues = {}
    for channel in ("chat:5", "operator_chats", "user_chats:9", "user_cabinets:9", "cabinet_telemetry:3"):
        queues[channel] = await event_bus.subscribe(channel)

    await realtime_events.publish_message_created(5, {"id": 1})
    await realtime_events.publish_message_updated(5, {"id": 1})
    await realtime_events.publish_message_deleted(5, 1)
    await realtime_events.publish_reaction_changed(5, 1)
    await realtime_events.publish_messages_read(5, [1, 2], 9)
    await realtime_events.publish_message_pinned(5, 1)
    await realtime_events.publish_message_unpinned(5, 1)
    await realtime_events.publish_chat_updated(5, {"id": 5, "user_id": 9})
    await realtime_events.publish_chat_created(5, {"id": 5, "user_id": 9})
    await realtime_events.publish_chat_updated(6, {"id": 6})           # без владельца — только операторам
    await realtime_events.publish_cabinet_created(3, 4, [9])
    await realtime_events.publish_telemetry_event(3, 77)

    def drain(channel):
        queue, events = queues[channel], []
        while not queue.empty():
            events.append(queue.get_nowait())
        return events

    chat_events = drain("chat:5")
    assert [e["type"] for e in chat_events] == [
        "message.created", "message.updated", "message.deleted", "message.reaction_changed",
        "message.read", "message.pinned", "message.unpinned",
    ]
    assert chat_events[4]["data"] == {"message_ids": [1, 2], "reader_id": 9}
    assert [e["type"] for e in drain("operator_chats")] == ["chat.updated", "chat.created", "chat.updated"]
    assert [e["type"] for e in drain("user_chats:9")] == ["chat.updated", "chat.created"]
    assert drain("user_cabinets:9") == [{"type": "cabinet.created", "cabinet_id": 3, "project_id": 4}]
    assert drain("cabinet_telemetry:3") == [{"type": "telemetry.created", "cabinet_id": 3, "event_id": 77}]
    for channel, queue in queues.items():
        await event_bus.unsubscribe(channel, queue)


async def test_slow_subscriber_loses_events_instead_of_blocking_others():
    slow = await event_bus.subscribe("burst")
    fast = await event_bus.subscribe("burst")

    for n in range(101):
        await event_bus.publish("burst", {"type": "tick", "n": n})
        if fast.qsize() >= 50:
            while not fast.empty():
                fast.get_nowait()

    assert slow.qsize() == 100            # переполнение не уронило публикацию
    await event_bus.unsubscribe("burst", slow)
    await event_bus.unsubscribe("burst", fast)
    assert _subscribers("burst") == 0


async def test_event_bus_tracks_multi_connection_user_presence():
    q1 = await event_bus.subscribe("chat:55", user_id=10)
    q2 = await event_bus.subscribe("chat:55", user_id=10)
    assert event_bus.is_user_subscribed("chat:55", 10) is True
    assert event_bus.is_user_subscribed("chat:55", 11) is False

    await event_bus.unsubscribe("chat:55", q1)
    assert event_bus.is_user_subscribed("chat:55", 10) is True

    await event_bus.unsubscribe("chat:55", q2)
    assert event_bus.is_user_subscribed("chat:55", 10) is False


async def test_chat_list_events_respect_channel_scope_and_hide_notes_from_operators():
    op_q = await event_bus.subscribe("operator_chats")
    user_q = await event_bus.subscribe("user_chats:9")
    try:
        await realtime_events.publish_chat_updated(
            1, {"id": 1, "user_id": 9, "chat_type": "notes", "last_message_text": "Секрет"},
        )
        await realtime_events.publish_chat_updated(
            2, {"id": 2, "user_id": 9, "chat_type": "support"},
            notify_operators=False, notify_owner=True,
        )
        await realtime_events.publish_chat_updated(
            3, {"id": 3, "user_id": 9, "chat_type": "support"},
            notify_operators=True, notify_owner=False,
        )

        op_events = []
        while not op_q.empty():
            op_events.append(op_q.get_nowait())
        user_events_list = []
        while not user_q.empty():
            user_events_list.append(user_q.get_nowait())

        assert [e["chat_id"] for e in op_events] == [3]
        assert [e["chat_id"] for e in user_events_list] == [1, 2]
    finally:
        await event_bus.unsubscribe("operator_chats", op_q)
        await event_bus.unsubscribe("user_chats:9", user_q)


async def test_chat_deleted_and_cleared_publish_to_expected_channels():
    chat_q = await event_bus.subscribe("chat:12")
    op_q = await event_bus.subscribe("operator_chats")
    user_q = await event_bus.subscribe("user_chats:9")
    try:
        await realtime_events.publish_chat_cleared(12, {"id": 12, "user_id": 9, "chat_type": "support"})
        await realtime_events.publish_chat_deleted(12, chat_owner_id=9, is_notes=False)
        await realtime_events.publish_chat_deleted(13, chat_owner_id=9, is_notes=True)

        def drain(q):
            out = []
            while not q.empty():
                out.append(q.get_nowait())
            return out

        assert [e["type"] for e in drain(chat_q)] == ["chat.cleared", "chat.deleted"]
        assert [(e["type"], e["chat_id"]) for e in drain(op_q)] == [("chat.updated", 12), ("chat.deleted", 12)]
        assert [(e["type"], e["chat_id"]) for e in drain(user_q)] == [
            ("chat.updated", 12), ("chat.deleted", 12), ("chat.deleted", 13),
        ]
    finally:
        await event_bus.unsubscribe("chat:12", chat_q)
        await event_bus.unsubscribe("operator_chats", op_q)
        await event_bus.unsubscribe("user_chats:9", user_q)


# --- SSE ---

class _Request:
    def __init__(self):
        self.disconnected = False

    async def is_disconnected(self):
        return self.disconnected


def test_sse_event_format():
    text = operator_events._format_event({"type": "message.created", "data": {"текст": "привет"}})

    assert text.startswith("event: message.created\ndata: ")
    assert "привет" in text and text.endswith("\n\n")      # кириллица не экранируется
    assert operator_events._format_event({"x": 1}).startswith("event: message\n")


async def test_sse_stream_greets_delivers_pings_and_unsubscribes(monkeypatch):
    monkeypatch.setattr(operator_events, "_HEARTBEAT_SECONDS", 0.02)
    request = _Request()
    stream = operator_events._sse_stream(request, "sse-test", 5)

    assert "event: connected" in await stream.__anext__()
    assert _subscribers("sse-test") == 1
    await event_bus.publish("sse-test", {"type": "chat.updated", "chat_id": 1})
    assert "event: chat.updated" in await stream.__anext__()
    assert await stream.__anext__() == ": ping\n\n"          # тишина — держим соединение живым

    request.disconnected = True
    with pytest.raises(StopAsyncIteration):
        await stream.__anext__()
    assert _subscribers("sse-test") == 0


async def test_operator_chat_stream_checks_access_on_every_connection(monkeypatch):
    request = _Request()
    ticket = issue_ticket(5, SCOPE_OPERATOR)

    async def deny(chat_id, user_id):
        return False

    async def allow(chat_id, user_id):
        return (chat_id, user_id) == (12, 5)

    monkeypatch.setattr(operator_events, "check_chat_access", deny)
    with pytest.raises(PermissionDeniedError):
        await operator_events.stream_chat(request, 12, ticket=ticket)
    with pytest.raises(AuthenticationError):
        await operator_events.stream_chat(request, 12, ticket="не-билет")

    monkeypatch.setattr(operator_events, "check_chat_access", allow)
    response = await operator_events.stream_chat(request, 12, ticket=ticket)
    assert response.media_type == "text/event-stream"
    assert response.headers["x-accel-buffering"] == "no" and response.headers["cache-control"] == "no-cache"
    await response.body_iterator.aclose()


async def test_operator_list_and_telemetry_streams_use_their_channels():
    request = _Request()
    ticket = issue_ticket(5, SCOPE_OPERATOR)

    chats = await operator_events.stream_operator_chats(request, ticket=ticket)
    telemetry = await operator_events.stream_cabinet_telemetry(request, 8, ticket=ticket)
    assert "event: connected" in await chats.body_iterator.__anext__()
    assert "event: connected" in await telemetry.body_iterator.__anext__()

    assert _subscribers("operator_chats") >= 1 and _subscribers("cabinet_telemetry:8") == 1
    await chats.body_iterator.aclose()
    await telemetry.body_iterator.aclose()
    assert _subscribers("cabinet_telemetry:8") == 0


# --- WebSocket ---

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

    def hang_up(self):
        self._inbox.put_nowait(_DISCONNECT)


async def _run(endpoint, ws, *args, **kwargs):
    task = asyncio.create_task(endpoint(ws, *args, **kwargs))
    await asyncio.sleep(0)
    return task


async def test_user_chat_list_socket_delivers_events_until_the_client_leaves():
    ws = _FakeWebSocket()
    ticket = issue_ticket(21, SCOPE_USER)
    task = await _run(user_events.ws_chats, ws, ticket=ticket)

    await _until(lambda: ws.sent)
    assert ws.accepted and ws.sent[0] == {"type": "connected"}
    await realtime_events.publish_chat_updated(7, {"id": 7, "user_id": 21})
    await _until(lambda: len(ws.sent) == 2)
    assert ws.sent[1]["type"] == "chat.updated" and ws.sent[1]["chat_id"] == 7

    ws.hang_up()
    await asyncio.wait_for(task, 1)
    assert _subscribers("user_chats:21") == 0


async def test_socket_sends_pings_while_nothing_happens(monkeypatch):
    monkeypatch.setattr(user_events, "_HEARTBEAT_SECONDS", 0.02)
    ws = _FakeWebSocket()
    task = await _run(user_events.ws_cabinets, ws, ticket=issue_ticket(22, SCOPE_USER))

    await _until(lambda: {"type": "ping"} in ws.sent)
    await realtime_events.publish_cabinet_created(3, 4, [22])
    await _until(lambda: any(e.get("type") == "cabinet.created" for e in ws.sent))

    ws.hang_up()
    await asyncio.wait_for(task, 1)
    assert _subscribers("user_cabinets:22") == 0


@pytest.mark.parametrize("endpoint,args", [
    (user_events.ws_chats, ()),
    (user_events.ws_chat, (5,)),
    (user_events.ws_cabinets, ()),
    (user_events.ws_cabinet_telemetry, (5,)),
])
async def test_sockets_refuse_a_bad_or_foreign_ticket(endpoint, args):
    for ticket in ("не-билет", issue_ticket(1, SCOPE_OPERATOR)):
        ws = _FakeWebSocket()

        await endpoint(ws, *args, ticket=ticket)

        assert ws.closed_with == 4401 and not ws.accepted


async def test_chat_socket_checks_access_to_the_chat(monkeypatch):
    allowed = {(5, 30)}

    async def check(chat_id, user_id):
        return (chat_id, user_id) in allowed

    monkeypatch.setattr(user_events, "check_chat_access", check)
    refused = _FakeWebSocket()
    await user_events.ws_chat(refused, 5, ticket=issue_ticket(31, SCOPE_USER))
    assert refused.closed_with == 4403 and not refused.accepted

    ws = _FakeWebSocket()
    task = await _run(user_events.ws_chat, ws, 5, ticket=issue_ticket(30, SCOPE_USER))
    await _until(lambda: ws.sent)
    await realtime_events.publish_message_created(5, {"id": 99, "text": "Привет"})
    await _until(lambda: len(ws.sent) == 2)
    assert ws.sent[1]["data"]["text"] == "Привет"
    ws.hang_up()
    await asyncio.wait_for(task, 1)
    assert _subscribers("chat:5") == 0


async def test_telemetry_socket_checks_access_to_the_cabinet(monkeypatch):
    from app.services import telemetry_service

    async def check(cabinet_id, user_id):
        return user_id == 40

    monkeypatch.setattr(telemetry_service, "check_cabinet_telemetry_access", check)
    refused = _FakeWebSocket()
    await user_events.ws_cabinet_telemetry(refused, 8, ticket=issue_ticket(41, SCOPE_USER))
    assert refused.closed_with == 4403

    ws = _FakeWebSocket()
    task = await _run(user_events.ws_cabinet_telemetry, ws, 8, ticket=issue_ticket(40, SCOPE_USER))
    await _until(lambda: ws.sent)
    await realtime_events.publish_telemetry_event(8, 123)
    await _until(lambda: len(ws.sent) == 2)
    assert ws.sent[1] == {"type": "telemetry.created", "cabinet_id": 8, "event_id": 123}
    ws.hang_up()
    await asyncio.wait_for(task, 1)
    assert _subscribers("cabinet_telemetry:8") == 0


# --- права на поток проверяются по базе, а не только по билету ---

async def test_streams_refuse_a_user_who_may_no_longer_stream(streaming_allowed):
    streaming_allowed.allowed = False
    request = _Request()

    for open_stream in (
        lambda ticket: operator_events.stream_operator_chats(request, ticket=ticket),
        lambda ticket: operator_events.stream_cabinet_telemetry(request, 8, ticket=ticket),
        lambda ticket: operator_events.stream_admin_updates(request, ticket=ticket),
    ):
        with pytest.raises(AuthenticationError):
            await open_stream(issue_ticket(5, SCOPE_OPERATOR))

    ws = _FakeWebSocket()
    await user_events.ws_chats(ws, ticket=issue_ticket(21, SCOPE_USER))
    assert ws.closed_with == 4401 and not ws.accepted


async def test_a_running_sse_stream_ends_when_the_operator_loses_the_right(monkeypatch, streaming_allowed):
    monkeypatch.setattr(operator_events, "_HEARTBEAT_SECONDS", 0.01)
    monkeypatch.setattr(operator_events, "RECHECK_SECONDS", 0.03)
    stream = operator_events._sse_stream(_Request(), "sse-revoked", 5)

    assert "event: connected" in await stream.__anext__()
    await asyncio.sleep(0.05)                       # прошла минута проверки
    streaming_allowed.allowed = False                # оператора разжаловали

    with pytest.raises(StopAsyncIteration):
        for _ in range(20):
            await stream.__anext__()
    assert _subscribers("sse-revoked") == 0
    assert (5, SCOPE_OPERATOR) in streaming_allowed.calls


async def test_a_running_socket_is_closed_when_the_user_is_blocked(monkeypatch, streaming_allowed):
    monkeypatch.setattr(user_events, "_HEARTBEAT_SECONDS", 0.01)
    monkeypatch.setattr(user_events, "RECHECK_SECONDS", 0.03)
    ws = _FakeWebSocket()
    task = await _run(user_events.ws_chats, ws, ticket=issue_ticket(21, SCOPE_USER))

    await _until(lambda: ws.sent)
    streaming_allowed.allowed = False                # пользователя заблокировали

    await _until(lambda: ws.closed_with == 4403)
    ws.hang_up()
    await asyncio.wait_for(task, 1)
    assert _subscribers("user_chats:21") == 0


@pytest.fixture
def own_session(db_session, monkeypatch):
    class Ctx:
        async def __aenter__(self):
            return db_session

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr("app.database.AsyncSessionLocal", lambda: Ctx())


async def test_streaming_right_is_read_from_the_database(own_session, make_user):
    from app.core.stream_access import may_stream

    client = await make_user()
    blocked_client = await make_user(is_active=False)
    staff = {role: await make_user(role) for role in ("operator", "admin", "superadmin")}
    blocked_operator = await make_user("operator", is_active=False)

    assert await may_stream(client.id, SCOPE_USER) and not await may_stream(blocked_client.id, SCOPE_USER)
    assert not await may_stream(999999, SCOPE_USER)
    assert not await may_stream(client.id, SCOPE_OPERATOR)            # обычному пользователю операторский поток закрыт
    for user in staff.values():
        assert await may_stream(user.id, SCOPE_OPERATOR) and await may_stream(user.id, SCOPE_USER)
    assert not await may_stream(blocked_operator.id, SCOPE_OPERATOR)


# --- Единый SSE-поток обновлений админ-панели (/operator/events/updates) ---

async def test_admin_updates_stream_delivers_all_domain_events_and_pings(monkeypatch, streaming_allowed):
    monkeypatch.setattr(operator_events, "_HEARTBEAT_SECONDS", 0.02)
    streaming_allowed.role = "admin"
    request = _Request()
    resp = await operator_events.stream_admin_updates(request, ticket=issue_ticket(50, SCOPE_OPERATOR))
    stream = resp.body_iterator

    try:
        connected = await stream.__anext__()
        assert connected == 'event: connected\ndata: {"type": "connected"}\n\n'
        assert _subscribers(realtime_events.ADMIN_UPDATES_CHANNEL) >= 1
        assert _subscribers(realtime_events.admin_notifications_channel(50)) == 1
        assert _subscribers(realtime_events.ADMIN_AUDIT_CHANNEL) == 0

        await realtime_events.publish_projects_changed(10)
        await realtime_events.publish_cabinets_changed(20, 10)
        await realtime_events.publish_documents_changed(30, 20, 10)
        await realtime_events.publish_photos_changed(40, 20, 10)
        await realtime_events.publish_requests_changed("service", 50, cabinet_id=20, project_id=10)
        await realtime_events.publish_reclamations_changed(60)
        await realtime_events.publish_users_changed(70, project_id=10, cabinet_id=20)
        await realtime_events.publish_kb_changed(80)
        await realtime_events.publish_faq_changed()
        await realtime_events.publish_tags_changed("document")
        await realtime_events.publish_registers_changed(20)
        await realtime_events.publish_settings_changed()

        expected = [
            ("projects.changed", {"project_id": 10}),
            ("cabinets.changed", {"cabinet_id": 20, "project_id": 10}),
            ("documents.changed", {"document_id": 30, "cabinet_id": 20, "project_id": 10}),
            ("photos.changed", {"photo_id": 40, "cabinet_id": 20, "project_id": 10}),
            ("requests.changed", {"kind": "service", "id": 50, "cabinet_id": 20, "project_id": 10}),
            ("reclamations.changed", {"reclamation_id": 60}),
            ("users.changed", {"user_id": 70, "project_id": 10, "cabinet_id": 20}),
            ("kb.changed", {"article_id": 80}),
            ("faq.changed", {}),
            ("tags.changed", {"scope": "document"}),
            ("registers.changed", {"cabinet_id": 20}),
            ("settings.changed", {}),
        ]
        for exp_type, exp_data in expected:
            chunk = await stream.__anext__()
            assert chunk.startswith(f"event: {exp_type}\ndata: ")
            payload = json.loads(chunk.split("data: ", 1)[1].strip())
            assert payload == {"type": exp_type, "data": exp_data}

        assert await stream.__anext__() == ": ping\n\n"
    finally:
        await stream.aclose()

    assert _subscribers(realtime_events.admin_notifications_channel(50)) == 0


async def test_admin_updates_stream_filters_audit_and_notifications_server_side(monkeypatch, streaming_allowed):
    monkeypatch.setattr(operator_events, "_HEARTBEAT_SECONDS", 0.02)

    # 1) operator (user 61) и superadmin (user 62) одновременно подключены
    streaming_allowed.role = "operator"
    op_resp = await operator_events.stream_admin_updates(_Request(), ticket=issue_ticket(61, SCOPE_OPERATOR))
    op_stream = op_resp.body_iterator

    streaming_allowed.role = "superadmin"
    sa_resp = await operator_events.stream_admin_updates(_Request(), ticket=issue_ticket(62, SCOPE_OPERATOR))
    sa_stream = sa_resp.body_iterator

    try:
        assert "event: connected" in await op_stream.__anext__()
        assert "event: connected" in await sa_stream.__anext__()

        # Аудит идёт только superadmin, оператору не приходит
        await realtime_events.publish_audit_created()
        # Персональное уведомление для user 61 — только 61, не 62
        await realtime_events.publish_notification_changed(61)
        # Персональное уведомление для user 62 — только 62, не 61
        await realtime_events.publish_notification_changed(62)

        op_evt = await op_stream.__anext__()
        assert op_evt.startswith("event: notification.changed\n")
        assert json.loads(op_evt.split("data: ", 1)[1]) == {
            "type": "notification.changed", "data": {"user_id": 61},
        }
        # Следующий элемент у оператора — ping (никаких audit.created или чужих уведомлений)
        assert await op_stream.__anext__() == ": ping\n\n"

        sa_evt1 = await sa_stream.__anext__()
        assert sa_evt1.startswith("event: audit.created\n")
        assert json.loads(sa_evt1.split("data: ", 1)[1]) == {"type": "audit.created", "data": {}}

        sa_evt2 = await sa_stream.__anext__()
        assert sa_evt2.startswith("event: notification.changed\n")
        assert json.loads(sa_evt2.split("data: ", 1)[1]) == {
            "type": "notification.changed", "data": {"user_id": 62},
        }
        assert await sa_stream.__anext__() == ": ping\n\n"
    finally:
        await op_stream.aclose()
        await sa_stream.aclose()


async def test_admin_updates_stream_drops_audit_when_superadmin_demoted(monkeypatch, streaming_allowed):
    monkeypatch.setattr(operator_events, "_HEARTBEAT_SECONDS", 0.01)
    monkeypatch.setattr(operator_events, "RECHECK_SECONDS", 0.02)
    streaming_allowed.role = "superadmin"
    resp = await operator_events.stream_admin_updates(_Request(), ticket=issue_ticket(63, SCOPE_OPERATOR))
    stream = resp.body_iterator
    try:
        assert "event: connected" in await stream.__anext__()
        assert _subscribers(realtime_events.ADMIN_AUDIT_CHANNEL) == 1

        streaming_allowed.role = "admin"
        await asyncio.sleep(0.04)
        assert await stream.__anext__() == ": ping\n\n"
        assert _subscribers(realtime_events.ADMIN_AUDIT_CHANNEL) == 0
    finally:
        await stream.aclose()


async def test_admin_update_publishers_are_best_effort(monkeypatch):
    async def broken_publish(channel, event):
        raise RuntimeError("boom")

    monkeypatch.setattr(realtime_events.event_bus, "publish", broken_publish)
    # Ни один паблишер не должен ронять вызывающий код
    await realtime_events.publish_projects_changed(1)
    await realtime_events.publish_notification_changed(1)
    await realtime_events.publish_audit_created()


async def test_mutations_publish_admin_updates_and_audit_on_commit(db_session):
    from app.schemas.tags import TagCreateIn
    from app.services.audit_service import AuditLogger
    from app.services.tag_service import TagService

    updates_q = await event_bus.subscribe(realtime_events.ADMIN_UPDATES_CHANNEL)
    audit_q = await event_bus.subscribe(realtime_events.ADMIN_AUDIT_CHANNEL)
    try:
        tag = await TagService(db_session).create(TagCreateIn(name="sse-test-tag", scope="document"))
        evt = updates_q.get_nowait()
        assert evt == {"type": "tags.changed", "data": {"scope": "document"}}

        # Rollback не должен публиковать audit.created
        AuditLogger(db_session).log("test.rollback", "tag", tag.id, None, "admin", {})
        await db_session.flush()
        await db_session.rollback()
        await asyncio.sleep(0.02)
        assert audit_q.empty()

        # Commit должен опубликовать ровно одно audit.created
        AuditLogger(db_session).log("test.commit", "tag", tag.id, None, "admin", {})
        await db_session.commit()
        await _until(lambda: not audit_q.empty())
        assert audit_q.get_nowait() == {"type": "audit.created", "data": {}}
    finally:
        await event_bus.unsubscribe(realtime_events.ADMIN_UPDATES_CHANNEL, updates_q)
        await event_bus.unsubscribe(realtime_events.ADMIN_AUDIT_CHANNEL, audit_q)
