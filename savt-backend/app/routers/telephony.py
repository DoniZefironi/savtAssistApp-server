import asyncio
import logging
import re
from traceback import extract_tb

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_session, require_telephony_secret
from app.schemas.telephony import AnswerQuestionIn, AnswerQuestionOut, ResolveObjectIn, ResolveObjectOut
from app.services.telephony_service import answer_question, resolve_object


_log = logging.getLogger(__name__)
_ANSWER_TIMEOUT_SECONDS = 8
_ANSWER_STAGES = {
    "_exact_faq_answer": "faq",
    "embed_query": "embedding",
    "knowledge_query_vector": "embedding",
    "retrieve_public_knowledge": "index_search",
    "retrieve_telephony_documents": "document_search",
    "_generate_grounded_answer": "generation",
}
_PROVIDER_STATUS = re.compile(
    r"(?:AIAI\.BY вернул HTTP|Вайбкод вернул HTTP|Yandex (?:embed|complete)) ([1-5][0-9]{2})\b"
)


router = APIRouter(
    prefix="/internal/telephony",
    tags=["internal: telephony"],
    dependencies=[Depends(require_telephony_secret)],
)


@router.post("/resolve-object", response_model=ResolveObjectOut)
async def resolve_telephony_object(
    payload: ResolveObjectIn,
    session: AsyncSession = Depends(get_session),
) -> ResolveObjectOut:
    return await resolve_object(session, payload)


@router.post("/answer-question", response_model=AnswerQuestionOut)
async def answer_telephony_question(
    payload: AnswerQuestionIn,
    session: AsyncSession = Depends(get_session),
) -> AnswerQuestionOut:
    try:
        async with asyncio.timeout(_ANSWER_TIMEOUT_SECONDS):
            return await answer_question(session, payload.question, payload.confirmed_object)
    except Exception as exc:
        cause = exc.__cause__ if isinstance(exc, TimeoutError) else None
        trace = (cause or exc).__traceback__
        stage = next(
            (_ANSWER_STAGES[frame.name] for frame in reversed(extract_tb(trace))
             if frame.name in _ANSWER_STAGES),
            "answer",
        )
        provider_status = _PROVIDER_STATUS.match(str(exc))
        _log.warning(
            "Ответ для телефонии недоступен stage=%s type=%s provider_http=%s",
            stage, type(exc).__name__, provider_status[1] if provider_status else "-",
        )
        raise HTTPException(status_code=503, detail="Не удалось ответить на вопрос") from None
