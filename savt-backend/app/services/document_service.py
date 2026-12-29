from pathlib import Path

from fastapi import UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import STAFF_ROLE_NAMES
from app.core.exceptions import AlreadyExistsError, NotFoundError, PermissionDeniedError
from app.models.document import Document
from app.models.role import Role
from app.repositories.document import DocumentRepository, DocumentRequestRepository, PhotoRepository
from app.repositories.favorite import FavoriteRepository
from app.repositories.tag import TagRepository
from app.repositories.user import UserRepository
from app.services import project_folder_service
from app.services.audit_service import AuditLogger
from app.services.index_queue import enqueue_source
from app.services.realtime_events import (
    publish_documents_changed,
    publish_photos_changed,
    publish_requests_changed,
)
from app.services.request_resolution import ensure_pending, resolve_request
from app.services.upload_service import UPLOAD_ROOT
from app.schemas.documents import (
    ApproveDocumentRequestIn,
    DocumentOut,
    DocumentRequestOut,
    DocumentUpdateIn,
    PhotoOut,
    PhotoUpdateIn,
    RejectDocumentRequestIn,
    UserDocumentOut,
)
from app.schemas.pagination import PageOut, make_page
from app.services.upload_service import save_attachment_with_meta


class AdminDocumentService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.doc_repo = DocumentRepository(session)
        self.photo_repo = PhotoRepository(session)
        self.request_repo = DocumentRequestRepository(session)
        self.tag_repo = TagRepository(session)
        self.user_repo = UserRepository(session)
        self.audit = AuditLogger(session)

    # Заявитель узнаёт о решении, а не выясняет его, заходя в приложение
    async def _notify(self, user_id: int, title: str, body: str | None, data: dict) -> None:
        from app.services.notification_service import NotificationService
        await NotificationService(self.session).send(
            user_id=user_id, type_="request_status",
            title=title, body=body or "Решение принято администратором", data=data,
        )

    async def create_document(
        self,
        file: UploadFile,
        cabinet_id: int | None,
        project_id: int | None,
        title: str | None,
        requires_approval: bool,
        is_internal: bool = False,
        actor_id: int = 0,
        actor_role: str = "admin",
        *,
        allow_telephony_answers: bool = True,
    ) -> DocumentOut:
        info = await save_attachment_with_meta(file)
        doc = await self.doc_repo.create(
            cabinet_id=cabinet_id,
            project_id=project_id,
            title=title or (file.filename or "Документ"),
            doc_type=info.doc_type,
            file_url=info.url,
            file_size_bytes=info.file_size_bytes,
            mime_type=info.mime_type,
            requires_approval=requires_approval,
            is_internal=is_internal,
            allow_telephony_answers=allow_telephony_answers,
        )
        await self.session.flush()
        self.audit.log("document.create", "document", doc.id, actor_id, actor_role,
                       {"title": doc.title, "cabinet_id": cabinet_id, "project_id": project_id})
        await enqueue_source(self.session, "document", doc.id)
        await self.session.commit()
        await self.session.refresh(doc)
        await publish_documents_changed(doc.id, cabinet_id, project_id)
        project_folder_service.schedule_document_mirror(doc.id)
        return DocumentOut.model_validate(doc)

    # Единственный способ изменить requires_approval/is_internal после создания —
    # нужно, в частности, чтобы разобрать документы, автоматически подхваченные
    # с NAS как is_internal=True (см. project_folder_service.import_new_files_from_nas):
    # без этого их некому было бы вручную открыть.
    async def update_document(
        self, doc_id: int, data: DocumentUpdateIn, actor_id: int = 0, actor_role: str = "admin",
    ) -> DocumentOut:
        doc = await self.doc_repo.get_by_id(doc_id)
        if doc is None:
            raise NotFoundError("Документ не найден")
        changed = data.model_dump(exclude_unset=True, exclude_none=True)
        for field, value in changed.items():
            setattr(doc, field, value)
        if changed:
            self.audit.log("document.update", "document", doc_id, actor_id, actor_role, {"fields": list(changed.keys())})
            if "is_internal" in changed or changed.get("allow_telephony_answers") is True:
                await enqueue_source(self.session, "document", doc_id)
            await self.session.commit()
            await self.session.refresh(doc)
            await publish_documents_changed(doc.id, doc.cabinet_id, doc.project_id)
        return DocumentOut.model_validate(doc)

    async def list_documents(
        self,
        cabinet_id: int | None = None,
        project_id: int | None = None,
        doc_type: str | None = None,
        requires_approval: bool | None = None,
        is_internal: bool | None = None,
        format: str | None = None,
        search: str | None = None,
        tag_ids: list[int] | None = None,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        page: int = 1,
        size: int = 20,
    ) -> PageOut[DocumentOut]:
        items, total = await self.doc_repo.list_admin(
            cabinet_id=cabinet_id,
            project_id=project_id,
            doc_type=doc_type,
            requires_approval=requires_approval,
            is_internal=is_internal,
            format=format,
            search=search,
            tag_ids=tag_ids,
            sort_by=sort_by,
            sort_order=sort_order,
            offset=(page - 1) * size,
            limit=size,
        )
        tags_map = await self.tag_repo.get_tags_for_documents([d.id for d in items])
        out = []
        for d in items:
            doc_out = DocumentOut.model_validate(d)
            doc_out.tags = [t for t in tags_map.get(d.id, [])]
            out.append(doc_out)
        return make_page(out, total, page, size)

    async def delete_document(self, doc_id: int, actor_id: int = 0, actor_role: str = "admin") -> None:
        from sqlalchemy import delete as sa_delete
        from app.models.embedding import Embedding
        doc = await self.doc_repo.get_by_id(doc_id)
        if doc is None:
            raise NotFoundError("Документ не найден")
        self.audit.log("document.delete", "document", doc_id, actor_id, actor_role, {"title": doc.title})
        await self.session.execute(
            sa_delete(Embedding).where(
                Embedding.source_type == "document",
                Embedding.source_id == doc_id,
            )
        )
        cabinet_id, project_id, title, file_url = doc.cabinet_id, doc.project_id, doc.title, doc.file_url
        await self.doc_repo.delete(doc)
        await self.session.commit()
        await publish_documents_changed(doc_id, cabinet_id, project_id)
        project_folder_service.schedule_document_removal(
            cabinet_id=cabinet_id, project_id=project_id, title=title, file_url=file_url,
        )

    async def create_photo(
        self,
        file: UploadFile,
        cabinet_id: int | None,
        caption: str | None,
        sort_order: int,
        project_id: int | None = None,
    ) -> PhotoOut:
        info = await save_attachment_with_meta(file)
        photo = await self.photo_repo.create(
            cabinet_id=cabinet_id,
            project_id=project_id,
            url=info.url,
            caption=caption,
            sort_order=sort_order,
        )
        await self.session.commit()
        await self.session.refresh(photo)
        await publish_photos_changed(photo.id, cabinet_id, project_id)
        return PhotoOut.model_validate(photo)

    async def list_photos(
        self,
        cabinet_id: int | None,
        page: int = 1,
        size: int = 50,
        project_id: int | None = None,
        search: str | None = None,
        has_caption: bool | None = None,
        sort_by: str = "sort_order",
        sort_order: str = "asc",
    ) -> PageOut[PhotoOut]:
        items, total = await self.photo_repo.list_all(
            cabinet_id=cabinet_id,
            project_id=project_id,
            search=search,
            has_caption=has_caption,
            sort_by=sort_by,
            sort_order=sort_order,
            offset=(page - 1) * size,
            limit=size,
        )
        return make_page([PhotoOut.model_validate(p) for p in items], total, page, size)

    async def update_photo(self, photo_id: int, data: PhotoUpdateIn) -> PhotoOut:
        photo = await self.photo_repo.get_by_id(photo_id)
        if photo is None:
            raise NotFoundError("Фото не найдено")
        for field, value in data.model_dump(exclude_unset=True).items():
            setattr(photo, field, value)
        await self.session.commit()
        await self.session.refresh(photo)
        await publish_photos_changed(photo.id, photo.cabinet_id, photo.project_id)
        return PhotoOut.model_validate(photo)

    async def delete_photo(self, photo_id: int) -> None:
        photo = await self.photo_repo.get_by_id(photo_id)
        if photo is None:
            raise NotFoundError("Фото не найдено")
        cabinet_id, project_id, nas_filename = photo.cabinet_id, photo.project_id, photo.nas_filename
        await self.photo_repo.delete(photo)
        await self.session.commit()
        await publish_photos_changed(photo_id, cabinet_id, project_id)
        project_folder_service.schedule_photo_removal(
            cabinet_id=cabinet_id, project_id=project_id, nas_filename=nas_filename,
        )

    async def list_requests(
        self, status: str | None = None, page: int = 1, size: int = 20,
        resolved_by_admin_id: int | None = None,
        search: str | None = None,
        sort_by: str = "created_at",
        sort_order: str = "desc",
    ) -> PageOut[DocumentRequestOut]:
        rows, total = await self.request_repo.list_admin(
            status=status, resolved_by_admin_id=resolved_by_admin_id, search=search,
            sort_by=sort_by, sort_order=sort_order,
            offset=(page - 1) * size, limit=size
        )
        admin_names = await self.user_repo.get_names_by_ids(
            [req.resolved_by_admin_id for req, _ in rows if req.resolved_by_admin_id]
        )
        items = [
            DocumentRequestOut(
                id=req.id,
                user_id=req.user_id,
                user_full_name=user.full_name,
                user_phone=user.phone,
                user_type=user.user_type,
                organization_name=user.organization_name,
                user_is_verified=user.is_verified,
                user_registered_at=user.created_at,
                document_id=req.document_id,
                cabinet_id=req.cabinet_id,
                project_id=req.project_id,
                doc_type=req.doc_type,
                status=req.status,
                user_message=req.user_message,
                admin_response=req.admin_response,
                resolved_by_admin_id=req.resolved_by_admin_id,
                resolved_by_admin_name=admin_names.get(req.resolved_by_admin_id),
                created_at=req.created_at,
                resolved_at=req.resolved_at,
            )
            for req, user in rows
        ]
        return make_page(items, total, page, size)

    async def approve_request(
        self, request_id: int, data: ApproveDocumentRequestIn, admin_id: int, actor_role: str = "admin"
    ) -> None:
        req = await self.request_repo.get_by_id(request_id)
        if req is None:
            raise NotFoundError("Заявка не найдена")
        ensure_pending(req)
        if req.document_id is None:
            raise AlreadyExistsError("Сначала укажите документ в заявке")
        await self.doc_repo.grant_access(req.user_id, req.document_id, admin_id)
        resolve_request(req, "approved", data.admin_response, admin_id)
        self.audit.log("document_request.approve", "document_request", request_id, admin_id, actor_role,
                       {"user_id": req.user_id, "document_id": req.document_id})
        await self.session.commit()
        await publish_requests_changed("document", request_id, cabinet_id=req.cabinet_id, project_id=req.project_id)
        await self._notify(req.user_id, "Доступ к документу открыт",
                           data.admin_response or "Документ доступен для скачивания",
                           {"type": "document_request", "document_id": str(req.document_id)})

    async def reject_request(
        self, request_id: int, data: RejectDocumentRequestIn, admin_id: int, actor_role: str = "admin"
    ) -> None:
        req = await self.request_repo.get_by_id(request_id)
        if req is None:
            raise NotFoundError("Заявка не найдена")
        ensure_pending(req)
        resolve_request(req, "rejected", data.admin_response, admin_id)
        self.audit.log("document_request.reject", "document_request", request_id, admin_id, actor_role,
                       {"user_id": req.user_id, "reason": data.admin_response})
        await self.session.commit()
        await publish_requests_changed("document", request_id, cabinet_id=req.cabinet_id, project_id=req.project_id)
        await self._notify(req.user_id, "Заявка на доступ к документу отклонена",
                           data.admin_response, {"type": "document_request"})


class UserDocumentService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.doc_repo = DocumentRepository(session)
        self.request_repo = DocumentRequestRepository(session)
        self.tag_repo = TagRepository(session)
        self.favorite_repo = FavoriteRepository(session)
        self.user_repo = UserRepository(session)

    async def ensure_visible_by_id(self, user_id: int, doc_id: int) -> None:
        """Для тех, кто работает с документом по одному номеру (избранное): нет такого, служебный
        или не виден пользователю — один и тот же NotFoundError."""
        doc = await self.doc_repo.get_by_id(doc_id)
        if doc is None or doc.is_internal:
            raise NotFoundError("Документ не найден")
        await self._ensure_visible(user_id, doc)

    async def _ensure_visible(self, user_id: int, doc: Document) -> None:
        """Документ виден тому, у кого есть доступ к его ШУ или проекту (та же модель, что у
        списков выше), и сотрудникам: админ-панель скачивает документы этой же ручкой. Остальным
        отвечаем как на несуществующий — по коду ответа нельзя узнать, что документ есть."""
        user = await self.user_repo.get_by_id(user_id)
        role = await self.session.get(Role, user.role_id) if user is not None else None
        if role is not None and role.name in STAFF_ROLE_NAMES:
            return
        if doc.cabinet_id is not None:
            from app.repositories.cabinet import CabinetRepository
            visible = await CabinetRepository(self.session).user_has_access(user_id, doc.cabinet_id)
        else:
            from app.repositories.project import UserProjectRepository
            visible = await UserProjectRepository(self.session).find_active(user_id, doc.project_id) is not None
        if not visible:
            raise NotFoundError("Документ не найден")

    async def list_documents(
        self,
        user_id: int,
        cabinet_id: int | None = None,
        tag_ids: list[int] | None = None,
        doc_type: str | None = None,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        page: int = 1,
        size: int = 20,
    ) -> PageOut[UserDocumentOut]:
        # Без этой проверки список документов чужого ШУ (тайтлы, теги, и —
        # для документов без requires_approval — прямые ссылки на скачивание)
        # был бы виден любому авторизованному пользователю по одному только ID
        # ШУ в пути, в обход всей остальной модели доступа проекта.
        if cabinet_id is not None:
            from app.repositories.cabinet import CabinetRepository
            if not await CabinetRepository(self.session).user_has_access(user_id, cabinet_id):
                raise PermissionDeniedError("У вас нет доступа к этому ШУ")
        rows, total = await self.doc_repo.list_for_user(
            user_id=user_id, cabinet_id=cabinet_id,
            tag_ids=tag_ids, doc_type=doc_type,
            sort_by=sort_by, sort_order=sort_order,
            offset=(page - 1) * size, limit=size,
        )
        doc_ids = [doc.id for doc, _ in rows]
        tags_map = await self.tag_repo.get_tags_for_documents(doc_ids)
        favorited_ids = await self.favorite_repo.list_favorited_ids(user_id, "document", doc_ids)
        items = []
        for doc, access_doc_id in rows:
            has_access = not doc.requires_approval or access_doc_id is not None
            items.append(UserDocumentOut(
                id=doc.id,
                cabinet_id=doc.cabinet_id,
                project_id=doc.project_id,
                title=doc.title,
                doc_type=doc.doc_type,
                # Ограниченные документы не отдают прямую ссылку никому, даже тем,
                # кому доступ одобрен: подписанный /static/-URL можно переслать
                # третьему лицу, а GET /documents/{id}/download проверяет права
                # на каждое скачивание. Свободные документы отдаются ссылкой.
                file_url=doc.file_url if not doc.requires_approval else None,
                file_size_bytes=doc.file_size_bytes,
                mime_type=doc.mime_type,
                has_access=has_access,
                tags=tags_map.get(doc.id, []),
                is_favorited=doc.id in favorited_ids,
            ))
        return make_page(items, total, page, size)

    # Документация проекта в целом — отдельный список от документов ШУ
    # (см. list_documents), даже если ШУ входит в этот проект
    async def list_project_documents(
        self,
        user_id: int,
        project_id: int,
        tag_ids: list[int] | None = None,
        doc_type: str | None = None,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        page: int = 1,
        size: int = 20,
    ) -> PageOut[UserDocumentOut]:
        # Та же причина, что и в list_documents выше — без проверки членства
        # в проекте список документов чужого проекта был бы виден по ID в пути.
        from app.repositories.project import UserProjectRepository
        if not await UserProjectRepository(self.session).find_active(user_id, project_id):
            raise PermissionDeniedError("У вас нет доступа к этому проекту")
        rows, total = await self.doc_repo.list_for_project(
            user_id=user_id, project_id=project_id,
            tag_ids=tag_ids, doc_type=doc_type,
            sort_by=sort_by, sort_order=sort_order,
            offset=(page - 1) * size, limit=size,
        )
        doc_ids = [doc.id for doc, _ in rows]
        tags_map = await self.tag_repo.get_tags_for_documents(doc_ids)
        favorited_ids = await self.favorite_repo.list_favorited_ids(user_id, "document", doc_ids)
        items = []
        for doc, access_doc_id in rows:
            has_access = not doc.requires_approval or access_doc_id is not None
            items.append(UserDocumentOut(
                id=doc.id,
                cabinet_id=doc.cabinet_id,
                project_id=doc.project_id,
                title=doc.title,
                doc_type=doc.doc_type,
                # Ограниченные документы не отдают прямую ссылку никому, даже тем,
                # кому доступ одобрен: подписанный /static/-URL можно переслать
                # третьему лицу, а GET /documents/{id}/download проверяет права
                # на каждое скачивание. Свободные документы отдаются ссылкой.
                file_url=doc.file_url if not doc.requires_approval else None,
                file_size_bytes=doc.file_size_bytes,
                mime_type=doc.mime_type,
                has_access=has_access,
                tags=tags_map.get(doc.id, []),
                is_favorited=doc.id in favorited_ids,
            ))
        return make_page(items, total, page, size)

    async def get_file_path(self, user_id: int, doc_id: int) -> tuple[Path, str, str]:
        doc = await self.doc_repo.get_by_id(doc_id)
        # Служебный документ пользователю не показывается вовсе — отвечаем как на
        # несуществующий, чтобы по коду ответа нельзя было узнать, что он есть
        if doc is None or doc.is_internal:
            raise NotFoundError("Документ не найден")
        await self._ensure_visible(user_id, doc)
        if doc.requires_approval and not await self.doc_repo.has_access(user_id, doc_id):
            raise PermissionDeniedError("Нет доступа к этому документу")
        file_path = UPLOAD_ROOT / doc.file_url.removeprefix("/static/")
        if not file_path.is_file():
            raise NotFoundError("Файл документа не найден")
        return file_path, doc.mime_type, doc.title

    # Фото пользователю не показываются вообще — см. AdminDocumentService.list_photos,
    # им пользуются только GET /cabinets/{id}/photos и GET /projects/{id}/photos
    # под require_role(ADMIN, OPERATOR) (см. routers/documents.py).

    async def request_access(
        self, user_id: int, doc_id: int, user_message: str | None
    ) -> int:
        doc = await self.doc_repo.get_by_id(doc_id)
        # Служебный документ пользователю не виден, запрашивать к нему доступ нельзя
        if doc is None or doc.is_internal:
            raise NotFoundError("Документ не найден")
        await self._ensure_visible(user_id, doc)
        if not doc.requires_approval:
            raise AlreadyExistsError("Документ доступен без запроса")
        if await self.doc_repo.has_access(user_id, doc_id):
            raise AlreadyExistsError("Доступ уже есть")
        pending = await self.request_repo.find_pending(user_id, doc_id)
        if pending is not None:
            raise AlreadyExistsError("Заявка уже отправлена")

        req = await self.request_repo.create(
            user_id=user_id,
            document_id=doc_id,
            cabinet_id=doc.cabinet_id,
            project_id=doc.project_id,
            doc_type=doc.doc_type,
            user_message=user_message,
        )
        AuditLogger(self.session).log(
            "document_request.create", "document_request", req.id, user_id, "user",
            {"document_id": doc_id, "doc_type": doc.doc_type},
        )
        await self.session.commit()
        await publish_requests_changed("document", req.id, cabinet_id=doc.cabinet_id, project_id=doc.project_id)
        return req.id
