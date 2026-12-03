import logging
import re
from time import perf_counter

from pgvector.sqlalchemy import Vector
from sqlalchemy import String, and_, case, cast, func, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.embedding import E5_EMBEDDING_DIM, EMBEDDING_DIM, Embedding
from app.models.faq_entry import FaqEntry
from app.models.kb_article_attachment import KbArticleAttachment
from app.models.kbarticle import KbArticle
from app.services import yandex_service


logger = logging.getLogger(__name__)
_TOKEN = re.compile(r"[0-9a-zа-яё]+(?:[._/-][0-9a-zа-яё]+)*", re.IGNORECASE)
_EXPLICIT_IDENTIFIER = re.compile(
    r"\b(?:код(?:ом|а)?|ошибк[аиуы]|авари[яи]|модел[ьи])\s+[«\"№]?\s*([a-z]{2,16}|[0-9]+)\b"
    r"|\b(?:шкаф[ауы]?|шу|modbus)\s+№?\s*([0-9]+)\b",
    re.IGNORECASE,
)


def current_question(question: str) -> str:
    return question.split("\n\nКонтекст для уточнений", 1)[0]


def technical_terms(question: str) -> tuple[str, ...]:
    # Уточнение от АТС используется для смыслового поиска, но не задаёт новый код.
    question = current_question(question).lower()
    explicit = {left or right for left, right in _EXPLICIT_IDENTIFIER.findall(question)}
    terms = (
        token for token in _TOKEN.findall(question)
        if token in explicit or "_" in token or (
            any(char.isdecimal() for char in token) and not token.isdecimal()
        )
    )
    return tuple(dict.fromkeys(terms))


def _exact_identifier(term: str) -> str:
    # Code F743 must not match F7431, F743-2 or the end of a composite ID.
    return (
        r"(?<![[:alnum:]_/-])(?<![[:alnum:]]\.)" + re.escape(term)
        + r"(?![[:alnum:]_/-]|\.[[:alnum:]])"
    )


def contains_identifiers(text: str, terms: tuple[str, ...]) -> bool:
    return set(terms).issubset(_TOKEN.findall(text.lower()))


async def knowledge_query_vector(query: str):
    dimension = E5_EMBEDDING_DIM if settings.effective_embedding_provider == "local" else EMBEDDING_DIM
    return cast(await yandex_service.embed_query(query), Vector(dimension))


def knowledge_distance(vector):
    column = Embedding.embedding_e5 if settings.effective_embedding_provider == "local" else Embedding.embedding
    return column.op("<=>")(vector)


def general_knowledge_query(*columns):
    return select(*columns).select_from(Embedding).where(
        Embedding.index_model == settings.knowledge_index,
        Embedding.source_type.in_(("faq", "kb_article")),
    )


async def retrieve_public_knowledge(session: AsyncSession, query: str) -> list[str]:
    terms = technical_terms(query)
    if len(terms) > 8:
        return []
    started = perf_counter()
    try:
        vector = await knowledge_query_vector(query)
    finally:
        logger.info("telephony stage=embedding duration_ms=%.1f", (perf_counter() - started) * 1000)
    distance = knowledge_distance(vector)
    part = Embedding.meta["kb_part"].astext
    published_article = and_(Embedding.source_id == KbArticle.id, KbArticle.is_published.is_(True))
    faq_text = func.concat_ws("\n", func.left(FaqEntry.question, 500), func.left(FaqEntry.answer, 2500))
    legacy_text = func.left(KbArticle.content, 2500)
    patterns = [_exact_identifier(term) for term in terms]

    # Старые эмбеддинги статьи могут содержать закрытые вложения. Для них
    # до переиндексации используем только текст непосредственно из статьи.
    whole_records = (
        general_knowledge_query(
            case(
                (FaqEntry.id.is_not(None), func.concat("FAQ: ", faq_text)),
                else_=func.concat("База знаний: ", KbArticle.title, "\n", legacy_text),
            ).label("material"),
            func.min(distance).label("distance"),
        )
        .outerjoin(FaqEntry, and_(
            Embedding.source_type == "faq", Embedding.source_id == FaqEntry.id,
            FaqEntry.is_published.is_(True),
        ))
        .outerjoin(KbArticle, and_(
            Embedding.source_type == "kb_article", published_article,
        ))
        .where(or_(
            and_(FaqEntry.id.is_not(None), *(faq_text.op("~*")(pattern) for pattern in patterns)),
            and_(part.is_(None), func.btrim(KbArticle.content) != "",
                 *(legacy_text.op("~*")(pattern) for pattern in patterns)),
        ))
        .group_by(Embedding.source_type, Embedding.source_id, FaqEntry.id, KbArticle.id)
    )
    public_attachment = select(KbArticleAttachment.id).where(
        KbArticleAttachment.article_id == KbArticle.id,
        cast(KbArticleAttachment.id, String) == Embedding.meta["attachment_id"].astext,
        KbArticleAttachment.file_url == Embedding.meta["file_url"].astext,
        KbArticleAttachment.requires_approval.is_(False),
    ).exists()
    article_text = func.concat_ws("\n\n", KbArticle.title, KbArticle.content)
    article_chunks = (
        select(
            func.concat(
                case((part == "attachment", "Документ: "), else_="База знаний: "),
                KbArticle.title, "\n", Embedding.content,
            ).label("material"),
            distance.label("distance"),
        )
        .select_from(Embedding)
        .join(KbArticle, published_article)
        .where(
            Embedding.index_model == settings.knowledge_index,
            Embedding.source_type == "kb_article",
            or_(
                and_(
                    part == "body",
                    func.btrim(KbArticle.content) != "",
                    func.strpos(article_text, Embedding.content) > 0,
                ),
                and_(part == "attachment", public_attachment),
            ),
            *(Embedding.content.op("~*")(pattern) for pattern in patterns),
        )
    )
    stmt = union_all(whole_records, article_chunks).order_by("distance").limit(8)
    started = perf_counter()
    try:
        return (await session.execute(stmt)).scalars().all()
    finally:
        logger.info("telephony stage=index_search duration_ms=%.1f", (perf_counter() - started) * 1000)
