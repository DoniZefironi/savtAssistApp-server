from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app.core.security import create_access_token
from app.models.audit_log import AuditLog


def _headers(user):
    return {"Authorization": f"Bearer {create_access_token(user_id=user.id, role='user')}"}


@pytest.mark.parametrize("access", ["direct", "project"])
async def test_user_can_add_cabinet_location(
    access, api, db_session, make_user, make_project, make_cabinet, link_user_cabinet, link_user_project,
):
    user = await make_user()
    other_user = await make_user()
    project = await make_project()
    cabinet = await make_cabinet(project_id=project.id)
    if access == "direct":
        await link_user_cabinet(user, cabinet)
    else:
        await link_user_project(user, project)

    path = f"/cabinets/{cabinet.id}/location"
    location = {"latitude": 53.9, "longitude": 27.56}
    assert (await api.put(path, json=location)).status_code == 401
    assert (await api.put(path, headers=_headers(other_user), json=location)).status_code == 404
    for bad in ({"latitude": 53.9}, {**location, "latitude": 91}, {**location, "longitude": None}):
        assert (await api.put(path, headers=_headers(user), json=bad)).status_code == 422

    for _ in range(2):
        saved = await api.put(path, headers=_headers(user), json=location)
        assert saved.status_code == 200
        assert {field: saved.json()[field] for field in location} == location

    conflict = await api.put(path, headers=_headers(user), json={**location, "longitude": 28})
    assert conflict.status_code == 409
    detail = await api.get(f"/cabinets/{cabinet.id}", headers=_headers(user))
    assert {field: detail.json()[field] for field in location} == location
    log = (await db_session.scalars(
        select(AuditLog).where(AuditLog.action == "cabinet.location.add", AuditLog.entity_id == cabinet.id)
    )).one()
    assert log.actor_id == user.id


async def test_user_cannot_overwrite_saved_location_or_locate_deleted_cabinet(
    api, make_user, make_cabinet, link_user_cabinet,
):
    user = await make_user()
    saved = await make_cabinet(latitude=0, longitude=0)
    deleted = await make_cabinet(deleted_at=datetime.now(timezone.utc))
    for cabinet, status in ((saved, 409), (deleted, 404)):
        await link_user_cabinet(user, cabinet)
        response = await api.put(
            f"/cabinets/{cabinet.id}/location", headers=_headers(user),
            json={"latitude": 53.9, "longitude": 27.56},
        )
        assert response.status_code == status
