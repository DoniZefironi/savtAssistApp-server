import logging
import re
from time import perf_counter

from pgvector.sqlalchemy import Vector
from sqlalchemy import String, and_, case, cast, func, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.cabinets import Cabinet
from app.models.document import Document
from app.models.embedding import E5_EMBEDDING_DIM, EMBEDDING_DIM, Embedding
from app.models.faq_entry import FaqEntry
from app.models.kb_article_attachment import KbArticleAttachment
from app.models.kbarticle import KbArticle
from app.models.project import Project
from app.schemas.telephony import ConfirmedObjectIn
from app.services import yandex_service


logger = logging.getLogger(__name__)
_TOKEN = re.compile(r"[0-9a-zа-яё]+(?:[._/-][0-9a-zа-яё]+)*", re.IGNORECASE)
_EXPLICIT_IDENTIFIER = re.compile(
    r"\b(?:код(?:ом|а)?|ошибк[аиуы]|авари[яи]|модел[ьи])\s+[«\"№]?\s*([a-z]{2,16}|[0-9]+)\b"
    r"|\b(?:шкаф[ауы]?|шу|modbus)\s+№?\s*([0-9]+)\b",
    re.IGNORECASE,
)


_HOMOGLYPHS = str.maketrans({
    "а": "a", "в": "b", "с": "c", "е": "e", "ё": "e",
    "н": "h", "к": "k", "м": "m", "о": "o", "р": "p", "т": "t", "х": "x",
})
_HOMOGLYPH_CLASSES = {
    "a": "[aа]", "а": "[aа]",
    "b": "[bв]", "в": "[bв]",
    "c": "[cс]", "с": "[cс]",
    "e": "[eеё]", "е": "[eеё]", "ё": "[eеё]",
    "h": "[hн]", "н": "[hн]",
    "k": "[kк]", "к": "[kк]",
    "m": "[mм]", "м": "[mм]",
    "o": "[oо]", "о": "[oо]",
    "p": "[pр]", "р": "[pр]",
    "t": "[tт]", "т": "[tт]",
    "x": "[xх]", "х": "[xх]",
}
_SEP_RE = re.compile(r"[._/\s-]+")


def normalize_object_number(number: str) -> str:
    return _SEP_RE.sub("_", number.strip()).lower()


def _normalize_identifier(term: str) -> str:
    value = term.lower().replace("ё", "е")
    if any(char.isdecimal() for char in value):
        return value.translate(_HOMOGLYPHS)
    return value


def current_question(question: str) -> str:
    return question.split("\n\nКонтекст для уточнений", 1)[0]


def technical_terms(
    question: str, *, excluded_numbers: set[str] | frozenset[str] = frozenset(),
) -> tuple[str, ...]:
    # Уточнение от АТС используется для смыслового поиска, но не задаёт новый код.
    question = current_question(question).lower()
    excluded = {normalize_object_number(num) for num in excluded_numbers if num}
    excluded |= {num.replace("_", "") for num in excluded}
    explicit = {left or right for left, right in _EXPLICIT_IDENTIFIER.findall(question)}
    terms = []
    for token in _TOKEN.findall(question):
        if not (
            token in explicit or "_" in token or (
                any(char.isdecimal() for char in token) and not token.isdecimal()
            )
        ):
            continue
        canonical = normalize_object_number(token)
        if canonical in excluded or canonical.replace("_", "") in excluded:
            continue
        terms.append(token)
    return tuple(dict.fromkeys(terms))


def _exact_identifier(term: str) -> str:
    # Code F743 must not match F7431, F743-2 or the end of a composite ID.
    # For alphanumeric codes (like E36 / Е36), allow Cyrillic/Latin homoglyphs from Russian STT.
    if any(char.isdecimal() for char in term):
        body = "".join(_HOMOGLYPH_CLASSES.get(ch, re.escape(ch)) for ch in term.lower())
    else:
        body = re.escape(term)
    return (
        r"(?<![[:alnum:]_/-])(?<![[:alnum:]]\.)" + body
        + r"(?![[:alnum:]_/-]|\.[[:alnum:]])"
    )


def contains_identifiers(text: str, terms: tuple[str, ...]) -> bool:
    if not terms:
        return True
    tokens = {_normalize_identifier(token) for token in _TOKEN.findall(text.lower())}
    return {_normalize_identifier(term) for term in terms}.issubset(tokens)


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


async def telephony_query_vector(query: str):
    started = perf_counter()
    try:
        return await knowledge_query_vector(query)
    finally:
        logger.info("telephony stage=embedding duration_ms=%.1f", (perf_counter() - started) * 1000)


async def resolve_telephony_scope(
    session: AsyncSession, scope: ConfirmedObjectIn,
) -> tuple[set[int], set[int], set[str]]:
    """Вернуть (project_ids, cabinet_ids, numbers) для подтверждённого объекта телефонии.

    Для проекта включаются все активные дочерние проекты и их ШУ (как в чате).
    Для ШУ — только сам ШУ (проектные документы вне области отдельного ШУ).
    """
    if scope.kind == "cabinet":
        row = (await session.execute(
            select(Cabinet.id, Cabinet.object_number, Cabinet.project_id)
            .where(Cabinet.id == scope.id, Cabinet.deleted_at.is_(None))
        )).one_or_none()
        if row is None:
            return set(), set(), set()
        cabinet_id, cabinet_number, project_id = row
        numbers = {cabinet_number} if cabinet_number else set()
        if project_id is not None:
            proj = (await session.execute(
                select(Project.id, Project.production_number)
                .where(Project.id == project_id, Project.deleted_at.is_(None))
            )).one_or_none()
            if proj is None:
                return set(), set(), set()
            if proj[1]:
                numbers.add(proj[1])
        return set(), {cabinet_id}, numbers

    root = (await session.execute(
        select(Project.id, Project.production_number)
        .where(Project.id == scope.id, Project.deleted_at.is_(None))
    )).one_or_none()
    if root is None:
        return set(), set(), set()
    project_ids = {root[0]}
    numbers = {root[1]} if root[1] else set()
    frontier = {root[0]}
    while frontier:
        rows = (await session.execute(
            select(Project.id, Project.production_number).where(
                Project.parent_project_id.in_(frontier),
                Project.deleted_at.is_(None),
            )
        )).all()
        new_ids = {pid for pid, _ in rows} - project_ids
        if not new_ids:
            break
        project_ids |= new_ids
        numbers.update(num for _, num in rows if num)
        frontier = new_ids
    cabinet_rows = (await session.execute(
        select(Cabinet.id, Cabinet.object_number).where(
            Cabinet.project_id.in_(project_ids),
            Cabinet.deleted_at.is_(None),
        )
    )).all()
    cabinet_ids = {cid for cid, _ in cabinet_rows}
    numbers.update(num for _, num in cabinet_rows if num)
    return project_ids, cabinet_ids, numbers


def telephony_document_query(
    scope: ConfirmedObjectIn,
    *,
    project_ids: set[int] | None = None,
    cabinet_ids: set[int] | None = None,
):
    if project_ids is not None or cabinet_ids is not None:
        owners = []
        if project_ids:
            owners.append(Document.project_id.in_(project_ids))
        if cabinet_ids:
            owners.append(Document.cabinet_id.in_(cabinet_ids))
        if not owners:
            return None
        owner = owners[0] if len(owners) == 1 else or_(*owners)
    else:
        active_project = select(Project.id).where(Project.deleted_at.is_(None))
        active_cabinets = select(Cabinet.id).where(Cabinet.deleted_at.is_(None))
        if scope.kind == "cabinet":
            active_cabinets = active_cabinets.where(
                Cabinet.id == scope.id,
                or_(Cabinet.project_id.is_(None), Cabinet.project_id.in_(active_project)),
            )
            owner = Document.cabinet_id.in_(active_cabinets)
        else:
            project = active_project.where(Project.id == scope.id)
            owner = or_(
                Document.project_id.in_(project),
                Document.cabinet_id.in_(active_cabinets.where(Cabinet.project_id.in_(project))),
            )
    column = Embedding.embedding_e5 if settings.effective_embedding_provider == "local" else Embedding.embedding
    return (
        select(Document.id, Document.title, Embedding.content)
        .select_from(Embedding)
        .join(Document, Document.id == Embedding.source_id)
        .where(
            Embedding.source_type == "document",
            Embedding.index_model == settings.knowledge_index,
            column.is_not(None),
            or_(
                Embedding.meta["file_url"].astext.is_(None),
                Embedding.meta["file_url"].astext == Document.file_url,
            ),
            Embedding.meta["extraction_failed"].as_boolean().is_(False),
            Document.allow_telephony_answers.is_(True),
            Document.is_internal.is_(False),
            Document.requires_approval.is_(False),
            owner,
        )
    )


async def retrieve_telephony_documents(
    session: AsyncSession,
    candidates,
    query: str,
    vector,
    *,
    excluded_numbers: set[str] | frozenset[str] = frozenset(),
) -> list[tuple[int, str, str]]:
    started = perf_counter()
    try:
        patterns = [
            _exact_identifier(term)
            for term in technical_terms(query, excluded_numbers=excluded_numbers)
        ]
        stmt = candidates.where(
            *(Embedding.content.op("~*")(pattern) for pattern in patterns),
        ).order_by(knowledge_distance(vector), Embedding.id).limit(8)
        return (await session.execute(stmt)).tuples().all()
    finally:
        logger.info("telephony stage=document_search duration_ms=%.1f", (perf_counter() - started) * 1000)


async def retrieve_public_knowledge(
    session: AsyncSession,
    query: str,
    *,
    vector=None,
    excluded_numbers: set[str] | frozenset[str] = frozenset(),
) -> list[str]:
    terms = technical_terms(query, excluded_numbers=excluded_numbers)
    if len(terms) > 8:
        return []
    if vector is None:
        vector = await telephony_query_vector(query)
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
