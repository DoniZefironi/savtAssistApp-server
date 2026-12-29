from pathlib import Path

from fastapi import UploadFile
from sqlalchemy.ext.asyncio import AsyncSession
from app.services.index_queue import enqueue_source

from app.core.exceptions import AlreadyExistsError, NotFoundError
from app.repositories.favorite import FavoriteRepository
from app.repositories.kb import KbArticleRepository, KbCategoryRepository
from app.schemas.kb import (
    KbArticleCreateIn,
    KbArticleDetailOut,
    KbArticleListOut,
    KbArticleUpdateIn,
    KbAttachmentOut,
    KbCategoryCreateIn,
    KbCategoryOut,
    KbCategoryUpdateIn,
)
from app.schemas.pagination import PageOut, make_page
from app.schemas.tags import TagOut
from app.services.realtime_events import publish_kb_changed
from app.services.upload_service import UPLOAD_ROOT, save_attachment_with_meta


class KbCategoryService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.repo = KbCategoryRepository(session)

    async def create(self, data: KbCategoryCreateIn) -> KbCategoryOut:
        from app.repositories.kb import _make_slug
        cat = await self.repo.create(
            name=data.name,
            slug=_make_slug(data.name),
            parent_id=data.parent_id,
            description=data.description,
            sort_order=data.sort_order,
        )
        await self.session.commit()
        await publish_kb_changed(None)
        return KbCategoryOut.model_validate(cat)

    async def list_all(
        self,
        search: str | None = None,
        parent_id: int | None = None,
        sort_by: str = "sort_order",
        sort_order: str = "asc",
    ) -> list[KbCategoryOut]:
        cats = await self.repo.list_all(search, parent_id, sort_by, sort_order)
        return [KbCategoryOut.model_validate(c) for c in cats]

    async def update(self, cat_id: int, data: KbCategoryUpdateIn) -> KbCategoryOut:
        cat = await self.repo.get_by_id(cat_id)
        if cat is None:
            raise NotFoundError("Категория не найдена")
        for field, value in data.model_dump(exclude_unset=True).items():
            setattr(cat, field, value)
        await self.session.commit()
        await publish_kb_changed(None)
        return KbCategoryOut.model_validate(cat)

    async def delete(self, cat_id: int) -> None:
        from sqlalchemy import delete as sa_delete, select
        from app.models.embedding import Embedding
        from app.models.kbarticle import KbArticle

        cat = await self.repo.get_by_id(cat_id)
        if cat is None:
            raise NotFoundError("Категория не найдена")
        from app.models.kbcategory import KbCategory
        has_children = (await self.session.execute(
            select(KbCategory.id).where(KbCategory.parent_id == cat_id).limit(1)
        )).first() is not None
        if has_children:
            raise AlreadyExistsError("Сначала удалите или перенесите вложенные категории")

        # Статьи категории удалятся каскадом на уровне БД (ondelete=CASCADE) —
        # это в обход KbArticleService.delete(), который обычно чистит embeddings
        # сам, поэтому чистим их здесь заранее.
        article_ids = (await self.session.execute(
            select(KbArticle.id).where(KbArticle.category_id == cat_id)
        )).scalars().all()
        if article_ids:
            await self.session.execute(
                sa_delete(Embedding).where(
                    Embedding.source_type == "kb_article",
                    Embedding.source_id.in_(article_ids),
                )
            )

        await self.repo.delete(cat)
        await self.session.commit()
        await publish_kb_changed(None)


class KbArticleService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.repo = KbArticleRepository(session)
        self.favorite_repo = FavoriteRepository(session)

    async def create(self, data: KbArticleCreateIn) -> KbArticleDetailOut:
        article = await self.repo.create(
            category_id=data.category_id,
            title=data.title,
            description=data.description,
        )
        await enqueue_source(self.session, "kb_article", article.id)
        await self.session.commit()
        await self.session.refresh(article)
        await publish_kb_changed(article.id)
        return await self._to_detail(article)

    async def update(self, article_id: int, data: KbArticleUpdateIn) -> KbArticleDetailOut:
        article = await self.repo.get_by_id(article_id)
        if article is None:
            raise NotFoundError("Запись не найдена")
        for field, value in data.model_dump(exclude_unset=True).items():
            if field == "description":
                article.content = value
            else:
                setattr(article, field, value)
        await enqueue_source(self.session, "kb_article", article.id)
        await self.session.commit()
        await self.session.refresh(article)
        await publish_kb_changed(article.id)
        return await self._to_detail(article)

    async def delete(self, article_id: int) -> None:
        from sqlalchemy import delete as sa_delete
        from app.models.embedding import Embedding
        article = await self.repo.get_by_id(article_id)
        if article is None:
            raise NotFoundError("Запись не найдена")
        await self.session.execute(
            sa_delete(Embedding).where(
                Embedding.source_type == "kb_article",
                Embedding.source_id == article_id,
            )
        )
        await self.repo.delete(article)
        await self.session.commit()
        await publish_kb_changed(article_id)

    async def list_articles(
        self,
        category_id: int | None,
        tag_ids: list[int] | None,
        search: str | None,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        page: int = 1,
        size: int = 20,
        is_published: bool | None = True,
        user_id: int | None = None,
    ) -> PageOut[KbArticleListOut]:
        articles, total = await self.repo.list_articles(
            category_id=category_id,
            tag_ids=tag_ids,
            search=search,
            sort_by=sort_by,
            sort_order=sort_order,
            offset=(page - 1) * size,
            limit=size,
            is_published=is_published,
        )
        ids = [a.id for a in articles]
        tags_map = await self.repo.get_tags(ids)
        atts_counts = await self.repo.get_attachment_counts(ids)
        favorited_ids = (
            await self.favorite_repo.list_favorited_ids(user_id, "kb_article", ids)
            if user_id is not None else set()
        )

        items = [
            KbArticleListOut(
                id=a.id,
                category_id=a.category_id,
                title=a.title,
                slug=a.slug,
                description=a.content,
                version=a.version,
                is_published=a.is_published,
                created_at=a.created_at,
                tags=[TagOut.model_validate(t) for t in tags_map.get(a.id, [])],
                attachment_count=atts_counts.get(a.id, 0),
                is_favorited=a.id in favorited_ids,
            )
            for a in articles
        ]
        return make_page(items, total, page, size)

    async def get_detail(self, article_id: int, user_id: int | None = None) -> KbArticleDetailOut:
        article = await self.repo.get_by_id(article_id)
        if article is None or not article.is_published:
            raise NotFoundError("Запись не найдена")
        return await self._to_detail(article, user_id)

    async def add_attachment(self, article_id: int, file: UploadFile) -> KbAttachmentOut:
        article = await self.repo.get_by_id(article_id)
        if article is None:
            raise NotFoundError("Запись не найдена")
        info = await save_attachment_with_meta(file)
        title = file.filename or info.doc_type
        att = await self.repo.add_attachment(
            article_id=article_id,
            file_url=info.url,
            file_size_bytes=info.file_size_bytes,
            doc_type=info.doc_type,
            mime_type=info.mime_type,
            title=title,
        )
        await enqueue_source(self.session, "kb_article", article_id)
        await self.session.commit()
        await self.session.refresh(att)
        await publish_kb_changed(article_id)
        return KbAttachmentOut.model_validate(att)

    async def delete_attachment(self, article_id: int, att_id: int) -> None:
        att = await self.repo.get_attachment(att_id)
        if att is None or att.article_id != article_id:
            raise NotFoundError("Вложение не найдено")
        await self.repo.delete_attachment(att)
        await enqueue_source(self.session, "kb_article", article_id)
        await self.session.commit()
        await publish_kb_changed(article_id)

    async def download_attachment(self, article_id: int, att_id: int) -> tuple[Path, str, str]:
        att = await self.repo.get_attachment(att_id)
        if att is None or att.article_id != article_id:
            raise NotFoundError("Вложение не найдено")
        file_path = UPLOAD_ROOT / att.file_url.removeprefix("/static/")
        return file_path, att.mime_type, att.title

    async def _to_detail(self, article, user_id: int | None = None) -> KbArticleDetailOut:
        tags_map = await self.repo.get_tags([article.id])
        atts = await self.repo.get_attachments(article.id)
        is_favorited = (
            await self.favorite_repo.find(user_id, "kb_article", article.id) is not None
            if user_id is not None else False
        )
        return KbArticleDetailOut(
            id=article.id,
            category_id=article.category_id,
            title=article.title,
            slug=article.slug,
            description=article.content,
            version=article.version,
            is_published=article.is_published,
            created_at=article.created_at,
            updated_at=article.updated_at,
            tags=[TagOut.model_validate(t) for t in tags_map.get(article.id, [])],
            attachments=[KbAttachmentOut.model_validate(a) for a in atts],
            is_favorited=is_favorited,
        )
