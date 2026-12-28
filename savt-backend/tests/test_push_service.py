from unittest.mock import AsyncMock, Mock

from firebase_admin import messaging

from app.services import push_service


async def test_logs_fcm_rejections_and_removes_only_unregistered_tokens(monkeypatch, caplog):
    rows = Mock()
    rows.all.return_value = [("accepted-token",), ("expired-token",), ("other-project-token",)]
    session = Mock()
    session.get = AsyncMock(return_value=None)
    session.execute = AsyncMock(return_value=rows)
    batch = messaging.BatchResponse([
        messaging.SendResponse({"name": "message"}, None),
        messaging.SendResponse(None, messaging.UnregisteredError("Requested entity was not found.")),
        messaging.SendResponse(None, messaging.SenderIdMismatchError("SenderId mismatch")),
    ])
    monkeypatch.setattr(push_service, "is_firebase_ready", lambda: True)
    monkeypatch.setattr(messaging, "send_each", Mock(return_value=batch))
    drop_tokens = AsyncMock()
    monkeypatch.setattr(push_service, "_drop_dead_tokens", drop_tokens)

    await push_service.send_push(session, 1, "Title", "Body")

    drop_tokens.assert_awaited_once_with({"expired-token"})
    assert "UnregisteredError" in caplog.text
    assert "SenderIdMismatchError" in caplog.text
    assert "expired-token" not in caplog.text
    assert "other-project-token" not in caplog.text


async def test_skips_chat_message_push_while_user_is_viewing_that_chat(monkeypatch):
    from app.core.event_bus import event_bus

    session = Mock()
    session.get = AsyncMock(return_value=None)
    session.execute = AsyncMock()
    send_each = Mock()
    monkeypatch.setattr(push_service, "is_firebase_ready", lambda: True)
    monkeypatch.setattr(messaging, "send_each", send_each)

    queue = await event_bus.subscribe("chat:42", user_id=7)
    try:
        await push_service.send_push(
            session,
            7,
            "Ася",
            "Ответ",
            data={"chat_id": "42", "type": "chat_message"},
            notification_type="chat_message",
        )
    finally:
        await event_bus.unsubscribe("chat:42", queue)

    send_each.assert_not_called()
    session.execute.assert_not_called()


async def test_sends_chat_message_push_when_user_is_only_on_chat_list_or_other_chat(monkeypatch):
    from app.core.event_bus import event_bus

    rows = Mock()
    rows.all.return_value = [("valid-token",)]
    session = Mock()
    session.get = AsyncMock(return_value=None)
    session.execute = AsyncMock(return_value=rows)
    batch = messaging.BatchResponse([messaging.SendResponse({"name": "ok"}, None)])
    send_each = Mock(return_value=batch)
    monkeypatch.setattr(push_service, "is_firebase_ready", lambda: True)
    monkeypatch.setattr(messaging, "send_each", send_each)

    list_q = await event_bus.subscribe("user_chats:7", user_id=7)
    other_q = await event_bus.subscribe("chat:99", user_id=7)
    try:
        await push_service.send_push(
            session,
            7,
            "Ася",
            "Ответ",
            data={"chat_id": "42", "type": "chat_message"},
            notification_type="chat_message",
        )
    finally:
        await event_bus.unsubscribe("user_chats:7", list_q)
        await event_bus.unsubscribe("chat:99", other_q)

    send_each.assert_called_once()
