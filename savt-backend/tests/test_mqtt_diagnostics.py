from datetime import datetime, timedelta, timezone

import pytest

from app.config import settings
from app.models.cabinet_register_state import CabinetRegisterState


@pytest.mark.parametrize(("configured", "age", "expected"), [
    (False, None, "not_configured"),
    (True, None, "no_data"),
    (True, 1, "recent"),
    (True, 301, "stale"),
])
async def test_mqtt_diagnostics_use_register_receive_time(
    configured, age, expected, api, db_session, make_cabinet, tokens, monkeypatch,
):
    monkeypatch.setattr(settings, "telemetry_stale_seconds", 300)
    fields = dict(mqtt_host="10.1.0.58", mqtt_port=1883, mqtt_topic="test", mqtt_password="secret")
    cabinet = await make_cabinet(**(fields if configured else {}))
    if age is not None:
        db_session.add(CabinetRegisterState(
            cabinet_id=cabinet.id, address=100, value=1,
            updated_at=datetime.now(timezone.utc) - timedelta(seconds=age),
        ))
        await db_session.flush()

    response = await api.get(
        f"/admin/integrations/mqtt/{cabinet.id}",
        headers={"Authorization": f"Bearer {tokens['admin']}"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == expected
    assert (data["last_register_at"] is not None) == (age is not None)
    assert data["missing_fields"] == ([] if configured else ["host", "port", "topic"])
    assert "secret" not in response.text
