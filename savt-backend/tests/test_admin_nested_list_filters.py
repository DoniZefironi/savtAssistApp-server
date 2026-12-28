"""Серверный поиск, фильтрация и сортировка для списков внутри проектов и ШУ:
- GET /admin/documents (search по title/doc_type/тегам, is_internal, format)
- GET /admin/photos (search по caption, has_caption, sort_by/sort_order со стабильной вторичной сортировкой)
- GET /admin/projects/{project_id}/users (search по ФИО/телефону/user_id, user_type, sort_by/sort_order)
- GET /admin/cabinets/{cabinet_id}/users (то же + access_source фильтр и поле ответа)
- проверка 422 на невалидных Literal-значениях и доступности admin + operator."""
from datetime import datetime, timedelta, timezone

import pytest

from app.models.cabinet_photo import CabinetPhoto
from app.models.document_tag import DocumentTag
from app.models.tag import Tag


def _h(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# --- GET /admin/documents ---

async def test_admin_documents_search_is_internal_and_format(
    api, db_session, tokens, make_project, make_document,
):
    project = await make_project()
    open_pdf = await make_document(
        project_id=project.id, title="Паспорт насосной", doc_type="manual",
        mime_type="application/pdf", requires_approval=False, is_internal=False,
    )
    locked_img = await make_document(
        project_id=project.id, title="Электрическая схема", doc_type="scheme",
        mime_type="image/png", requires_approval=True, is_internal=False,
    )
    internal_doc = await make_document(
        project_id=project.id, title="Договор поставки", doc_type="contract",
        mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        requires_approval=False, is_internal=True,
    )
    no_mime = await make_document(
        project_id=project.id, title="Архив прошивки", doc_type="other",
        mime_type="", requires_approval=False, is_internal=False,
    )
    tag = Tag(name="Частотник", scope="document")
    db_session.add(tag)
    await db_session.flush()
    db_session.add(DocumentTag(document_id=locked_img.id, tag_id=tag.id))
    await db_session.flush()

    for role in ("admin", "operator"):
        headers = _h(tokens[role])
        # Поиск по названию, doc_type и названию тега
        r_title = await api.get("/admin/documents", params={"project_id": project.id, "search": "паспорт"}, headers=headers)
        assert r_title.status_code == 200
        assert [d["id"] for d in r_title.json()["items"]] == [open_pdf.id]

        r_type = await api.get("/admin/documents", params={"project_id": project.id, "search": "contract"}, headers=headers)
        assert [d["id"] for d in r_type.json()["items"]] == [internal_doc.id]

        r_tag = await api.get("/admin/documents", params={"project_id": project.id, "search": "частотник"}, headers=headers)
        assert [d["id"] for d in r_tag.json()["items"]] == [locked_img.id]

    headers = _h(tokens["admin"])
    # is_internal и «Открытые» (requires_approval=false & is_internal=false)
    r_internal = await api.get("/admin/documents", params={"project_id": project.id, "is_internal": True}, headers=headers)
    assert [d["id"] for d in r_internal.json()["items"]] == [internal_doc.id]

    r_open = await api.get(
        "/admin/documents",
        params={"project_id": project.id, "requires_approval": False, "is_internal": False},
        headers=headers,
    )
    assert {d["id"] for d in r_open.json()["items"]} == {open_pdf.id, no_mime.id}

    # format: pdf / image / other
    r_pdf = await api.get("/admin/documents", params={"project_id": project.id, "format": "pdf"}, headers=headers)
    assert [d["id"] for d in r_pdf.json()["items"]] == [open_pdf.id]

    r_img = await api.get("/admin/documents", params={"project_id": project.id, "format": "image"}, headers=headers)
    assert [d["id"] for d in r_img.json()["items"]] == [locked_img.id]

    r_other = await api.get("/admin/documents", params={"project_id": project.id, "format": "other"}, headers=headers)
    assert {d["id"] for d in r_other.json()["items"]} == {internal_doc.id, no_mime.id}


# --- GET /admin/photos ---

async def test_admin_photos_search_has_caption_and_sorting(
    api, db_session, tokens, make_cabinet,
):
    cabinet = await make_cabinet()
    t0 = datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)
    p1 = CabinetPhoto(cabinet_id=cabinet.id, url="/static/1.jpg", caption="Вид спереди", sort_order=2, created_at=t0)
    p2 = CabinetPhoto(cabinet_id=cabinet.id, url="/static/2.jpg", caption="   ", sort_order=1, created_at=t0 + timedelta(minutes=1))
    p3 = CabinetPhoto(cabinet_id=cabinet.id, url="/static/3.jpg", caption=None, sort_order=1, created_at=t0 + timedelta(minutes=2))
    p4 = CabinetPhoto(cabinet_id=cabinet.id, url="/static/4.jpg", caption="Аварийная лампа", sort_order=1, created_at=t0 + timedelta(minutes=3))
    db_session.add_all([p1, p2, p3, p4])
    await db_session.flush()

    headers = _h(tokens["operator"])

    # search по caption (регистронезависимо)
    r_search = await api.get("/admin/photos", params={"cabinet_id": cabinet.id, "search": "лампа"}, headers=headers)
    assert r_search.status_code == 200
    assert [p["id"] for p in r_search.json()["items"]] == [p4.id]

    # has_caption=true / false (пробелы считаются пустой подписью)
    r_with = await api.get("/admin/photos", params={"cabinet_id": cabinet.id, "has_caption": True}, headers=headers)
    assert {p["id"] for p in r_with.json()["items"]} == {p1.id, p4.id}

    r_without = await api.get("/admin/photos", params={"cabinet_id": cabinet.id, "has_caption": False}, headers=headers)
    assert {p["id"] for p in r_without.json()["items"]} == {p2.id, p3.id}

    # sort_order asc со стабильной вторичной сортировкой по id
    r_order = await api.get(
        "/admin/photos",
        params={"cabinet_id": cabinet.id, "sort_by": "sort_order", "sort_order": "asc"},
        headers=headers,
    )
    assert [p["id"] for p in r_order.json()["items"]] == [p2.id, p3.id, p4.id, p1.id]

    # created_at desc
    r_created = await api.get(
        "/admin/photos",
        params={"cabinet_id": cabinet.id, "sort_by": "created_at", "sort_order": "desc"},
        headers=headers,
    )
    assert [p["id"] for p in r_created.json()["items"]] == [p4.id, p3.id, p2.id, p1.id]

    # caption asc (без подписи в конце)
    r_caption = await api.get(
        "/admin/photos",
        params={"cabinet_id": cabinet.id, "sort_by": "caption", "sort_order": "asc", "has_caption": True},
        headers=headers,
    )
    assert [p["id"] for p in r_caption.json()["items"]] == [p4.id, p1.id]


# --- GET /admin/projects/{project_id}/users ---

async def test_project_users_search_filter_and_sort(
    api, tokens, make_project, make_user, link_user_project,
):
    project = await make_project()
    t0 = datetime(2026, 5, 1, 10, 0, tzinfo=timezone.utc)
    u1 = await make_user(full_name="Борисов Борис", phone="+375291110002", user_type="individual")
    u2 = await make_user(full_name="Андреев Андрей", phone="+375291110001", user_type="organization")
    await link_user_project(u1, project, added_at=t0)
    await link_user_project(u2, project, added_at=t0 + timedelta(hours=1))

    headers = _h(tokens["operator"])
    url = f"/admin/projects/{project.id}/users"

    # По умолчанию added_at desc
    r_default = await api.get(url, headers=headers)
    assert r_default.status_code == 200
    assert [u["user_id"] for u in r_default.json()] == [u2.id, u1.id]

    # Поиск по имени, телефону и user_id
    assert [u["user_id"] for u in (await api.get(url, params={"search": "борисов"}, headers=headers)).json()] == [u1.id]
    assert [u["user_id"] for u in (await api.get(url, params={"search": "1110001"}, headers=headers)).json()] == [u2.id]
    assert [u["user_id"] for u in (await api.get(url, params={"search": str(u1.id)}, headers=headers)).json()] == [u1.id]

    # Фильтр по user_type
    assert [u["user_id"] for u in (await api.get(url, params={"user_type": "organization"}, headers=headers)).json()] == [u2.id]

    # Сортировка по full_name asc и phone desc
    assert [u["user_id"] for u in (await api.get(url, params={"sort_by": "full_name", "sort_order": "asc"}, headers=headers)).json()] == [u2.id, u1.id]
    assert [u["user_id"] for u in (await api.get(url, params={"sort_by": "phone", "sort_order": "desc"}, headers=headers)).json()] == [u1.id, u2.id]


# --- GET /admin/cabinets/{cabinet_id}/users ---

async def test_cabinet_users_access_source_search_filter_and_sort(
    api, tokens, make_project, make_cabinet, make_user, link_user_project, link_user_cabinet,
):
    project = await make_project()
    cabinet = await make_cabinet(project_id=project.id)
    t0 = datetime(2026, 5, 1, 10, 0, tzinfo=timezone.utc)

    u_proj = await make_user(full_name="Алексеев Алексей", phone="+375292220001", user_type="organization")
    u_both = await make_user(full_name="Васильев Василий", phone="+375292220002", user_type="individual")
    u_direct = await make_user(full_name="Григорьев Григорий", phone="+375292220003", user_type="individual")

    await link_user_project(u_proj, project, added_at=t0)
    await link_user_project(u_both, project, added_at=t0 + timedelta(hours=1))
    await link_user_cabinet(u_both, cabinet, added_at=t0 + timedelta(hours=5))
    await link_user_cabinet(u_direct, cabinet, added_at=t0 + timedelta(hours=2))

    headers = _h(tokens["admin"])
    url = f"/admin/cabinets/{cabinet.id}/users"

    # Все пользователи: access_source проставлен, двойной путь считается "project"
    all_users = (await api.get(url, headers=headers)).json()
    assert [u["user_id"] for u in all_users] == [u_direct.id, u_both.id, u_proj.id]  # added_at desc
    sources = {u["user_id"]: u["access_source"] for u in all_users}
    assert sources == {u_proj.id: "project", u_both.id: "project", u_direct.id: "cabinet"}

    # Фильтр access_source
    only_proj = (await api.get(url, params={"access_source": "project"}, headers=headers)).json()
    assert {u["user_id"] for u in only_proj} == {u_proj.id, u_both.id}

    only_cab = (await api.get(url, params={"access_source": "cabinet"}, headers=headers)).json()
    assert [u["user_id"] for u in only_cab] == [u_direct.id]

    # Поиск по user_id + user_type + сортировка по full_name asc
    assert [u["user_id"] for u in (await api.get(url, params={"search": str(u_direct.id)}, headers=headers)).json()] == [u_direct.id]
    assert [u["user_id"] for u in (await api.get(url, params={"user_type": "organization"}, headers=headers)).json()] == [u_proj.id]
    assert [u["user_id"] for u in (await api.get(url, params={"sort_by": "full_name", "sort_order": "asc"}, headers=headers)).json()] == [
        u_proj.id, u_both.id, u_direct.id,
    ]


# --- валидация невалидных Literal-параметров (422) ---

@pytest.mark.parametrize("url,params", [
    ("/admin/documents", {"format": "docx"}),
    ("/admin/documents", {"sort_by": "unknown"}),
    ("/admin/documents", {"sort_order": "sideways"}),
    ("/admin/photos", {"sort_by": "url"}),
    ("/admin/photos", {"sort_order": "up"}),
    ("/admin/projects/1/users", {"user_type": "company"}),
    ("/admin/projects/1/users", {"sort_by": "email"}),
    ("/admin/projects/1/users", {"sort_order": "up"}),
    ("/admin/cabinets/1/users", {"user_type": "company"}),
    ("/admin/cabinets/1/users", {"access_source": "direct"}),
    ("/admin/cabinets/1/users", {"sort_by": "email"}),
    ("/admin/cabinets/1/users", {"sort_order": "up"}),
])
async def test_invalid_literal_query_params_return_422(api, tokens, url, params):
    resp = await api.get(url, params=params, headers=_h(tokens["operator"]))
    assert resp.status_code == 422, (url, params, resp.status_code, resp.text)
