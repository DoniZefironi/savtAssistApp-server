from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AlreadyExistsError, NotFoundError
from app.models.document import Document
from app.repositories.tag import TagRepository
from app.schemas.tags import TagCreateIn, TagOut
from app.services.realtime_events import (
    publish_documents_changed,
    publish_kb_changed,
    publish_tags_changed,
)


class TagService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.repo = TagRepository(session)

    async def list_all(self, scope: str | None = None) -> list[TagOut]:
        tags = await self.repo.get_all(scope=scope)
        return [TagOut.model_validate(t) for t in tags]

    async def create(self, data: TagCreateIn) -> TagOut:
        existing = await self.repo.get_by_name_and_scope(data.name, data.scope)
        if existing is not None:
            raise AlreadyExistsError(f"Тег '{data.name}' уже существует в области '{data.scope}'")
        tag = await self.repo.create(data.name, data.scope)
        await self.session.commit()
        await publish_tags_changed(tag.scope)
        return TagOut.model_validate(tag)

    async def delete(self, tag_id: int) -> None:
        tag = await self.repo.get_by_id(tag_id)
        if tag is None:
            raise NotFoundError("Тег не найден")
        scope = tag.scope
        await self.repo.delete(tag)
        await self.session.commit()
        await publish_tags_changed(scope)

    async def set_document_tags(self, document_id: int, tag_ids: list[int]) -> None:
        doc = await self.session.get(Document, document_id)
        await self.repo.set_document_tags(document_id, tag_ids)
        await self.session.commit()
        await publish_documents_changed(
            document_id,
            cabinet_id=doc.cabinet_id if doc is not None else None,
            project_id=doc.project_id if doc is not None else None,
        )

    async def set_article_tags(self, article_id: int, tag_ids: list[int]) -> None:
        await self.repo.set_article_tags(article_id, tag_ids)
        await self.session.commit()
        await publish_kb_changed(article_id)
