from typing import Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import RoleName
from app.core.dependencies import get_role_from_token, get_session, require_role
from app.core.exceptions import NotFoundError
from app.models.user import User
from app.repositories.document import PhotoRepository
from app.schemas.documents import (
    ApproveDocumentRequestIn,
    DocumentOut,
    DocumentRequestOut,
    DocumentUpdateIn,
    PhotoOut,
    PhotoUpdateIn,
    RejectDocumentRequestIn,
)
from app.schemas.pagination import PageOut
from app.services.document_service import AdminDocumentService
from app.services.photo_thumbnail_service import photo_thumbnail

router = APIRouter(tags=["admin: documents"])


# Загрузить документ
@router.post("/admin/documents", response_model=DocumentOut, status_code=status.HTTP_201_CREATED)
async def create_document(
    file: UploadFile = File(...),
    cabinet_id: str | None = Form(None, max_length=20),
    project_id: str | None = Form(None, max_length=20),
    title: str | None = Form(None, max_length=255),
    requires_approval: bool = Form(False),
    # служебный документ (счёт, договор) — пользователям не показывается вовсе
    is_internal: bool = Form(False),
    allow_telephony_answers: bool = Form(True),
    actor: User = Depends(require_role(RoleName.ADMIN)),
    actor_role: str = Depends(get_role_from_token),
    session: AsyncSession = Depends(get_session),
):
    cabinet_id = cabinet_id.strip() if cabinet_id else None
    project_id = project_id.strip() if project_id else None
    if bool(cabinet_id) == bool(project_id):
        raise HTTPException(status_code=422, detail="Нужно указать ровно одно из cabinet_id/project_id")
    if cabinet_id and not cabinet_id.isdigit():
        raise HTTPException(status_code=422, detail="cabinet_id должен быть числом")
    if project_id and not project_id.isdigit():
        raise HTTPException(status_code=422, detail="project_id должен быть числом")
    doc = await AdminDocumentService(session).create_document(
        file=file,
        cabinet_id=int(cabinet_id) if cabinet_id else None,
        project_id=int(project_id) if project_id else None,
        title=title.strip() or None if title else None,
        requires_approval=requires_approval,
        is_internal=is_internal,
        allow_telephony_answers=allow_telephony_answers,
        actor_id=actor.id,
        actor_role=actor_role,
    )
    return doc

# Все документы
@router.get("/admin/documents", response_model=PageOut[DocumentOut])
async def list_documents(
    cabinet_id: int | None = Query(None),
    project_id: int | None = Query(None),
    doc_type: str | None = Query(None),
    requires_approval: bool | None = Query(None),
    is_internal: bool | None = Query(None),
    format: Literal["pdf", "image", "other"] | None = Query(None),
    search: str | None = Query(None, min_length=1, max_length=200),
    tag_ids: list[int] = Query(default=[]),
    sort_by: Literal["title", "doc_type", "file_size_bytes", "created_at"] = Query("created_at"),
    sort_order: Literal["asc", "desc"] = Query("desc"),
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    _: User = Depends(require_role(RoleName.ADMIN, RoleName.OPERATOR)),
    session: AsyncSession = Depends(get_session),
):
    return await AdminDocumentService(session).list_documents(
        cabinet_id=cabinet_id, project_id=project_id, doc_type=doc_type,
        requires_approval=requires_approval, is_internal=is_internal,
        format=format, search=search,
        tag_ids=tag_ids or None,
        sort_by=sort_by, sort_order=sort_order,
        page=page, size=size,
    )

# Изменить уровень доступа (requires_approval/is_internal) — единственный способ
# открыть документ, автоматически подхваченный с NAS как is_internal=True
@router.patch("/admin/documents/{doc_id}", response_model=DocumentOut)
async def update_document(
    doc_id: int,
    payload: DocumentUpdateIn,
    actor: User = Depends(require_role(RoleName.ADMIN)),
    actor_role: str = Depends(get_role_from_token),
    session: AsyncSession = Depends(get_session),
):
    return await AdminDocumentService(session).update_document(doc_id, payload, actor.id, actor_role)

# Удалить документ
@router.delete("/admin/documents/{doc_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_document(
    doc_id: int,
    actor: User = Depends(require_role(RoleName.ADMIN)),
    actor_role: str = Depends(get_role_from_token),
    session: AsyncSession = Depends(get_session),
):
    await AdminDocumentService(session).delete_document(doc_id, actor.id, actor_role)

# Загрузить фото
@router.post("/admin/photos", response_model=PhotoOut, status_code=status.HTTP_201_CREATED)
async def create_photo(
    file: UploadFile = File(...),
    cabinet_id: str | None = Form(None, max_length=20),
    project_id: str | None = Form(None, max_length=20),
    caption: str | None = Form(None, max_length=500),
    sort_order: str = Form("0", max_length=10),
    _: User = Depends(require_role(RoleName.ADMIN)),
    session: AsyncSession = Depends(get_session),
):
    # Фото принадлежит либо ШУ, либо проекту — ровно одно из двух, как у документов
    cabinet_id = cabinet_id.strip() if cabinet_id else None
    project_id = project_id.strip() if project_id else None
    if bool(cabinet_id) == bool(project_id):
        raise HTTPException(status_code=422, detail="Нужно указать ровно одно из cabinet_id/project_id")
    if cabinet_id and not cabinet_id.isdigit():
        raise HTTPException(status_code=422, detail="cabinet_id должен быть числом")
    if project_id and not project_id.isdigit():
        raise HTTPException(status_code=422, detail="project_id должен быть числом")
    return await AdminDocumentService(session).create_photo(
        file=file,
        cabinet_id=int(cabinet_id) if cabinet_id else None,
        project_id=int(project_id) if project_id else None,
        caption=caption.strip() or None if caption else None,
        sort_order=int(sort_order) if sort_order and sort_order.strip().lstrip("-").isdigit() else 0,
    )

# Все фото
@router.get("/admin/photos", response_model=PageOut[PhotoOut])
async def list_photos(
    cabinet_id: int | None = Query(None),
    project_id: int | None = Query(None),
    search: str | None = Query(None, min_length=1, max_length=200),
    has_caption: bool | None = Query(None),
    sort_by: Literal["sort_order", "created_at", "caption"] = Query("sort_order"),
    sort_order: Literal["asc", "desc"] = Query("asc"),
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=200),
    _: User = Depends(require_role(RoleName.ADMIN, RoleName.OPERATOR)),
    session: AsyncSession = Depends(get_session),
):
    return await AdminDocumentService(session).list_photos(
        cabinet_id=cabinet_id, project_id=project_id,
        search=search, has_caption=has_caption,
        sort_by=sort_by, sort_order=sort_order,
        page=page, size=size,
    )

@router.get("/admin/photos/{photo_id}/thumbnail", response_class=Response)
async def get_photo_thumbnail(
    photo_id: int,
    _: User = Depends(require_role(RoleName.ADMIN, RoleName.OPERATOR)),
    session: AsyncSession = Depends(get_session),
):
    photo = await PhotoRepository(session).get_by_id(photo_id)
    if photo is None:
        raise NotFoundError("Фото не найдено")
    url = photo.url
    await session.rollback()
    image = await photo_thumbnail(url)
    if image is None:
        raise NotFoundError("Миниатюра недоступна")
    return Response(
        image, media_type="image/webp",
        headers={"Cache-Control": "private, max-age=60", "Vary": "Authorization"},
    )


# Изменить подпись
@router.patch("/admin/photos/{photo_id}", response_model=PhotoOut)
async def update_photo(
    photo_id: int,
    payload: PhotoUpdateIn,
    _: User = Depends(require_role(RoleName.ADMIN)),
    session: AsyncSession = Depends(get_session),
):
    return await AdminDocumentService(session).update_photo(photo_id, payload)

# Удалить фото
@router.delete("/admin/photos/{photo_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_photo(
    photo_id: int,
    _: User = Depends(require_role(RoleName.ADMIN)),
    session: AsyncSession = Depends(get_session),
):
    await AdminDocumentService(session).delete_photo(photo_id)

# Заявки на доступ
@router.get("/admin/document-requests", response_model=PageOut[DocumentRequestOut])
async def list_document_requests(
    status: str | None = Query(None, pattern="^(pending|approved|rejected)$"),
    resolved_by_admin_id: int | None = Query(None, gt=0),
    search: str | None = Query(None, min_length=1, max_length=200),
    sort_by: str = Query("created_at", pattern="^(created_at|resolved_at|status|user_full_name|doc_type)$"),
    sort_order: str = Query("desc", pattern="^(asc|desc)$"),
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    _: User = Depends(require_role(RoleName.ADMIN, RoleName.OPERATOR)),
    session: AsyncSession = Depends(get_session),
):
    return await AdminDocumentService(session).list_requests(
        status=status, page=page, size=size, resolved_by_admin_id=resolved_by_admin_id,
        search=search, sort_by=sort_by, sort_order=sort_order,
    )

# Одобрить
@router.post("/admin/document-requests/{request_id}/approve", status_code=status.HTTP_204_NO_CONTENT)
async def approve_document_request(
    request_id: int,
    payload: ApproveDocumentRequestIn,
    actor: User = Depends(require_role(RoleName.ADMIN, RoleName.OPERATOR)),
    actor_role: str = Depends(get_role_from_token),
    session: AsyncSession = Depends(get_session),
):
    await AdminDocumentService(session).approve_request(request_id, payload, actor.id, actor_role)

# Отклонить
@router.post("/admin/document-requests/{request_id}/reject", status_code=status.HTTP_204_NO_CONTENT)
async def reject_document_request(
    request_id: int,
    payload: RejectDocumentRequestIn,
    actor: User = Depends(require_role(RoleName.ADMIN, RoleName.OPERATOR)),
    actor_role: str = Depends(get_role_from_token),
    session: AsyncSession = Depends(get_session),
):
    await AdminDocumentService(session).reject_request(request_id, payload, actor.id, actor_role)
