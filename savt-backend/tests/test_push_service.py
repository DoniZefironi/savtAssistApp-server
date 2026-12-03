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
