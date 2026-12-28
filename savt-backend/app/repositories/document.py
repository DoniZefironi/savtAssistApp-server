from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.cabinet_photo import CabinetPhoto
from app.models.document import Document
from app.models.document_access import DocumentAccess
from app.models.document_request import DocumentRequest
from app.models.document_tag import DocumentTag
from app.models.tag import Tag
from app.models.user import User
from app.utils.db import any_of, fuzzy_condition, words_condition
from app.utils.search_labels import REQUEST_STATUS, label_condition

_SORT_COLUMNS = {
    "title": Document.title,
    "doc_type": Document.doc_type,
    "file_size_bytes": Document.file_size_bytes,
    "created_at": Document.created_at,
}


def _sort_column(sort_by: str):
    return _SORT_COLUMNS.get(sort_by, Document.created_at)


class DocumentRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def create(self, **kwargs) -> Document:
        doc = Document(**kwargs)
        self.session.add(doc)
        await self.session.flush()
        return doc

    async def get_by_id(self, doc_id: int) -> Document | None:
        return await self.session.get(Document, doc_id)

    async def delete(self, doc: Document) -> None:
        await self.session.delete(doc)
        await self.session.flush()

    async def list_admin(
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
        offset: int = 0,
        limit: int = 20,
    ) -> tuple[list[Document], int]:
        conditions = []
        if cabinet_id is not None:
            conditions.append(Document.cabinet_id == cabinet_id)
        if project_id is not None:
            conditions.append(Document.project_id == project_id)
        if doc_type:
            conditions.append(Document.doc_type == doc_type)
        if requires_approval is not None:
            conditions.append(Document.requires_approval == requires_approval)
        if is_internal is not None:
            conditions.append(Document.is_internal.is_(is_internal))
        if format == "pdf":
            conditions.append(Document.mime_type.ilike("%pdf%"))
        elif format == "image":
            conditions.append(Document.mime_type.ilike("image/%"))
        elif format == "other":
            conditions.append(or_(
                Document.mime_type.is_(None),
                and_(
                    ~Document.mime_type.ilike("%pdf%"),
                    ~Document.mime_type.ilike("image/%"),
                ),
            ))
        if search and search.strip():
            def _doc_word(word: str):
                tag_match_subq = (
                    select(DocumentTag.document_id)
                    .join(Tag, Tag.id == DocumentTag.tag_id)
                    .where(fuzzy_condition(word, Tag.name))
                    .scalar_subquery()
                )
                return any_of(
                    fuzzy_condition(word, Document.title, Document.doc_type),
                    Document.id.in_(tag_match_subq),
                )
            conditions.append(words_condition(search.strip(), _doc_word))
        if tag_ids:
            tag_subq = (
                select(DocumentTag.document_id)
                .where(DocumentTag.tag_id.in_(tag_ids))
                .distinct()
                .scalar_subquery()
            )
            conditions.append(Document.id.in_(tag_subq))

        count_stmt = select(func.count(Document.id))
        if conditions:
            count_stmt = count_stmt.where(*conditions)
        total = (await self.session.execute(count_stmt)).scalar() or 0

        sort_col = _sort_column(sort_by)
        order = sort_col.asc() if sort_order == "asc" else sort_col.desc()
        stmt = select(Document).order_by(order, Document.id.desc())
        if conditions:
            stmt = stmt.where(*conditions)
        result = await self.session.execute(stmt.offset(offset).limit(limit))
        return list(result.scalars().all()), total

    async def list_for_user(
        self,
        user_id: int,
        cabinet_id: int | None = None,
        tag_ids: list[int] | None = None,
        doc_type: str | None = None,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        offset: int = 0,
        limit: int = 20,
    ) -> tuple[list[tuple], int]:
        return await self._list_for_user_scoped(
            user_id, Document.cabinet_id == cabinet_id,
            tag_ids=tag_ids, doc_type=doc_type,
            sort_by=sort_by, sort_order=sort_order, offset=offset, limit=limit,
        )

    # Документы проекта в целом (не привязанные к конкретному ШУ) — отдельный
    # список, не подмешивается в list_for_user (см. решение по UX документации проекта)
    async def list_for_project(
        self,
        user_id: int,
        project_id: int,
        tag_ids: list[int] | None = None,
        doc_type: str | None = None,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        offset: int = 0,
        limit: int = 20,
    ) -> tuple[list[tuple], int]:
        return await self._list_for_user_scoped(
            user_id, Document.project_id == project_id,
            tag_ids=tag_ids, doc_type=doc_type,
            sort_by=sort_by, sort_order=sort_order, offset=offset, limit=limit,
        )

    async def _list_for_user_scoped(
        self,
        user_id: int,
        scope,
        tag_ids: list[int] | None = None,
        doc_type: str | None = None,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        offset: int = 0,
        limit: int = 20,
    ) -> tuple[list[tuple], int]:
        # Документы с requires_approval=True тоже видны в списке (чтобы
        # пользователь вообще знал об их существовании и мог запросить
        # доступ) — file_url для них скрывается на уровне сервиса
        # (UserDocumentService.list_documents), а не здесь.
        #
        # А вот is_internal отсекается прямо здесь: служебный документ не должен
        # быть виден пользователю вообще, даже названием в списке. Это и есть
        # разница между двумя флагами.
        conditions = [scope, Document.is_internal.is_(False)]
        if tag_ids:
            tag_subq = (
                select(DocumentTag.document_id)
                .where(DocumentTag.tag_id.in_(tag_ids))
                .distinct()
                .scalar_subquery()
            )
            conditions.append(Document.id.in_(tag_subq))
        if doc_type:
            conditions.append(Document.doc_type == doc_type)

        count_stmt = select(func.count(Document.id)).where(*conditions)
        total = (await self.session.execute(count_stmt)).scalar() or 0

        sort_col = _sort_column(sort_by)
        order = sort_col.asc() if sort_order == "asc" else sort_col.desc()

        stmt = (
            select(Document, DocumentAccess.document_id.label("access_doc_id"))
            .outerjoin(
                DocumentAccess,
                (DocumentAccess.document_id == Document.id) & (DocumentAccess.user_id == user_id),
            )
            .where(*conditions)
            .order_by(order)
            .offset(offset)
            .limit(limit)
        )
        result = await self.session.execute(stmt)
        return result.all(), total

    async def has_access(self, user_id: int, doc_id: int) -> bool:
        result = await self.session.execute(
            select(DocumentAccess).where(
                DocumentAccess.user_id == user_id,
                DocumentAccess.document_id == doc_id,
            )
        )
        return result.scalar_one_or_none() is not None

    async def grant_access(self, user_id: int, doc_id: int, admin_id: int) -> None:
        existing = await self.has_access(user_id, doc_id)
        if not existing:
            self.session.add(DocumentAccess(
                user_id=user_id,
                document_id=doc_id,
                granted_by_admin_id=admin_id,
            ))
            await self.session.flush()


class PhotoRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def create(self, **kwargs) -> CabinetPhoto:
        photo = CabinetPhoto(**kwargs)
        self.session.add(photo)
        await self.session.flush()
        return photo

    async def get_by_id(self, photo_id: int) -> CabinetPhoto | None:
        return await self.session.get(CabinetPhoto, photo_id)

    async def delete(self, photo: CabinetPhoto) -> None:
        await self.session.delete(photo)
        await self.session.flush()

    async def list_all(
        self,
        cabinet_id: int | None = None,
        project_id: int | None = None,
        search: str | None = None,
        has_caption: bool | None = None,
        sort_by: str = "sort_order",
        sort_order: str = "asc",
        offset: int = 0,
        limit: int = 50,
    ) -> tuple[list[CabinetPhoto], int]:
        # Фото принадлежат либо ШУ, либо проекту (см. CHECK у модели). Оба
        # фильтра пустые — выдача без ограничения, для админского списка.
        conditions = []
        if project_id is not None:
            conditions.append(CabinetPhoto.project_id == project_id)
        elif cabinet_id is not None:
            conditions.append(CabinetPhoto.cabinet_id == cabinet_id)
        if search and search.strip():
            conditions.append(fuzzy_condition(search.strip(), CabinetPhoto.caption))
        if has_caption is True:
            conditions.append(and_(
                CabinetPhoto.caption.isnot(None),
                func.btrim(CabinetPhoto.caption) != "",
            ))
        elif has_caption is False:
            conditions.append(or_(
                CabinetPhoto.caption.is_(None),
                func.btrim(CabinetPhoto.caption) == "",
            ))

        count_stmt = select(func.count(CabinetPhoto.id))
        if conditions:
            count_stmt = count_stmt.where(*conditions)
        total = (await self.session.execute(count_stmt)).scalar() or 0

        sort_col = {
            "sort_order": CabinetPhoto.sort_order,
            "created_at": CabinetPhoto.created_at,
            "caption": CabinetPhoto.caption,
        }.get(sort_by, CabinetPhoto.sort_order)
        if sort_by == "caption":
            primary = sort_col.asc().nullslast() if sort_order == "asc" else sort_col.desc().nullslast()
        else:
            primary = sort_col.asc() if sort_order == "asc" else sort_col.desc()

        stmt = select(CabinetPhoto).order_by(primary, CabinetPhoto.id.asc())
        if conditions:
            stmt = stmt.where(*conditions)
        result = await self.session.execute(stmt.offset(offset).limit(limit))
        return list(result.scalars().all()), total


class DocumentRequestRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def create(self, **kwargs) -> DocumentRequest:
        req = DocumentRequest(**kwargs)
        self.session.add(req)
        await self.session.flush()
        return req

    async def get_by_id(self, request_id: int) -> DocumentRequest | None:
        return await self.session.get(DocumentRequest, request_id)

    async def find_pending(self, user_id: int, document_id: int) -> DocumentRequest | None:
        result = await self.session.execute(
            select(DocumentRequest).where(
                DocumentRequest.user_id == user_id,
                DocumentRequest.document_id == document_id,
                DocumentRequest.status == "pending",
            )
        )
        return result.scalar_one_or_none()

    async def list_admin(
        self, status: str | None = None,
        resolved_by_admin_id: int | None = None,
        search: str | None = None,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        offset: int = 0, limit: int = 20
    ) -> tuple[list, int]:
        conditions = []
        if status:
            conditions.append(DocumentRequest.status == status)
        if resolved_by_admin_id is not None:
            conditions.append(DocumentRequest.resolved_by_admin_id == resolved_by_admin_id)
        if search:
            conditions.append(words_condition(search, lambda word: any_of(
                fuzzy_condition(
                    word,
                    User.full_name, User.phone, User.organization_name,
                    DocumentRequest.doc_type, DocumentRequest.user_message, DocumentRequest.admin_response,
                ),
                label_condition(word, DocumentRequest.status, REQUEST_STATUS),
            )))

        count_stmt = select(func.count(DocumentRequest.id)).join(User, User.id == DocumentRequest.user_id)
        if conditions:
            count_stmt = count_stmt.where(*conditions)
        total = (await self.session.execute(count_stmt)).scalar() or 0

        _sort_col = {
            "created_at": DocumentRequest.created_at,
            "resolved_at": DocumentRequest.resolved_at,
            "status": DocumentRequest.status,
            "user_full_name": User.full_name,
            "doc_type": DocumentRequest.doc_type,
        }.get(sort_by, DocumentRequest.created_at)
        order = _sort_col.asc() if sort_order == "asc" else _sort_col.desc()

        stmt = (
            select(DocumentRequest, User)
            .join(User, User.id == DocumentRequest.user_id)
        )
        if conditions:
            stmt = stmt.where(*conditions)
        result = await self.session.execute(stmt.order_by(order).offset(offset).limit(limit))
        return result.all(), total
