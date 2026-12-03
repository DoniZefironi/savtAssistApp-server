import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.config import settings
from app.models.embedding import EMBEDDING_DIM, Embedding
from app.models.faq_category import FaqCategory
from app.models.faq_entry import FaqEntry
from app.models.kb_article_attachment import KbArticleAttachment
from app.models.kbarticle import KbArticle
from app.models.kbcategory import KbCategory
from app.services import bot_indexer, yandex_service


PATH = "/internal/telephony/answer-question"
HEADERS = {"X-Telephony-Secret": "sip-test-secret"}
QUESTION = "Где найти инструкцию по подключению шкафа?"
ANSWER = "Инструкция находится в разделе «Документы» приложения."
VECTOR = [1.0] + [0.0] * (EMBEDDING_DIM - 1)


def _model_answer(answer, evidence=ANSWER):
    return json.dumps({"answer": answer, "evidence": evidence}, ensure_ascii=False)


@pytest.fixture
def ai(monkeypatch):
    monkeypatch.setattr(settings, "telephony_api_secret", HEADERS["X-Telephony-Secret"])
    embed = AsyncMock(return_value=VECTOR)
    complete = AsyncMock(return_value=_model_answer(ANSWER))
    monkeypatch.setattr(yandex_service, "embed_query", embed)
    monkeypatch.setattr(yandex_service, "complete", complete)
    monkeypatch.setattr(yandex_service, "embed_document", AsyncMock(return_value=VECTOR))
    monkeypatch.setattr(bot_indexer, "_EMBED_PAUSE_SECONDS", 0)
    return SimpleNamespace(embed=embed, complete=complete)


async def _faq(db_session, *, published=True, question=QUESTION, answer=ANSWER):
    category = FaqCategory(name="Инструкции")
    db_session.add(category)
    await db_session.flush()
    entry = FaqEntry(category_id=category.id, question=question, answer=answer, is_published=published)
    db_session.add(entry)
    await db_session.flush()
    db_session.add(Embedding(
        source_type="faq", source_id=entry.id, content="Устаревший ответ", embedding=VECTOR,
    ))
    await db_session.flush()


async def _kb(db_session, *, content=None, published=True):
    category = KbCategory(name="Подключение", slug="telephony-kb")
    db_session.add(category)
    await db_session.flush()
    article = KbArticle(
        category_id=category.id, title="Подключение шкафа", slug="telephony-connection",
        content=content, is_published=published,
    )
    db_session.add(article)
    await db_session.flush()
    db_session.add_all([
        KbArticleAttachment(
            article_id=article.id, file_url="/static/files/restricted.pdf", file_size_bytes=1,
            doc_type="pdf", mime_type="application/pdf", title="Закрытая инструкция", requires_approval=True,
        ),
        Embedding(
            source_type="kb_article", source_id=article.id, embedding=VECTOR,
            content="Текст закрытого вложения", meta={"title": "Заголовок закрытого вложения"},
        ),
    ])
    await db_session.flush()
    return article


async def _index_public_file(db_session, monkeypatch):
    article = await _kb(db_session)
    attachment = KbArticleAttachment(
        article_id=article.id, file_url="/static/files/manual.pdf", file_size_bytes=1,
        doc_type="pdf", mime_type="application/pdf", title="Руководство",
    )
    db_session.add(attachment)
    await db_session.flush()
    extract = AsyncMock(return_value=ANSWER)
    monkeypatch.setattr(bot_indexer, "_extract_text", extract)
    await bot_indexer.index_kb_article(db_session, article)
    extract.assert_awaited_once_with(attachment.file_url)
    return article, attachment


async def test_exact_faq_for_telephony_does_not_require_embeddings(api, db_session, ai):
    question = "Почему авария осталась активной после квитирования?"
    answer = "Квитирование подтверждает просмотр сообщения. Авария остаётся активной."
    await _faq(db_session, question=question, answer=answer)
    ai.embed.side_effect = RuntimeError("AIAI.BY вернул HTTP 503")

    response = await api.post(
        PATH, headers=HEADERS,
        json={"question": "ПОЧЕМУ АВАРИЯ осталась активной после квитирования"},
    )

    assert response.status_code == 200
    assert response.json() == {"status": "answered", "answer": answer}
    ai.embed.assert_not_awaited()
    ai.complete.assert_not_awaited()


@pytest.mark.parametrize("source", ["unpublished", "different_code", "ambiguous", "formatted"])
async def test_exact_phone_faq_does_not_bypass_checks_for_unsafe_matches(api, db_session, ai, source):
    question = "Что означает код Е-36?"
    answer = "Это сообщение контроллера."
    await _faq(
        db_session, question=question, published=source != "unpublished",
        answer="Подробности: https://example.com/" if source == "formatted" else answer,
    )
    if source == "ambiguous":
        category_id = await db_session.scalar(select(FaqCategory.id))
        db_session.add(FaqEntry(
            category_id=category_id, question=question,
            answer="Это сообщение привода.", is_published=True,
        ))
        await db_session.flush()
    asked = "Что означает код Е36?" if source == "different_code" else question
    ai.embed.side_effect = RuntimeError("AIAI.BY вернул HTTP 503")

    response = await api.post(PATH, headers=HEADERS, json={"question": asked})

    assert response.status_code == 503
    ai.embed.assert_awaited_once_with(asked)


async def test_answers_from_the_current_published_faq(api, db_session, ai):
    await _faq(db_session)

    response = await api.post(PATH, headers=HEADERS, json={"question": QUESTION})

    assert response.status_code == 200
    assert response.json() == {"status": "answered", "answer": ANSWER}
    ai.embed.assert_awaited_once_with(QUESTION)
    prompt = json.loads(ai.complete.call_args.args[1][0]["text"])
    assert prompt == {"question": QUESTION, "materials": [f"FAQ: {QUESTION}\n{ANSWER}"]}


async def test_phone_prompt_explains_where_to_find_app_sections(api, db_session, ai):
    await _faq(db_session)
    answer = (
        "В мобильном приложении Savt Assist откройте карточку вашего шкафа и перейдите в раздел «Документы»."
    )
    ai.complete.return_value = _model_answer(answer)

    response = await api.post(PATH, headers=HEADERS, json={"question": QUESTION})

    assert response.status_code == 200
    assert response.json() == {"status": "answered", "answer": answer}
    system = ai.complete.call_args.args[0]
    assert "явно назови мобильное приложение Savt Assist" in system
    assert "Упоминай приложение только когда ответ" in system


@pytest.mark.parametrize("question", [
    "Как подключать шкаф?",
    "Подскажите, как правильно подключить шкаф управления к питанию",
    "Шкаф управления, куда его подключить?",
])
async def test_physical_cabinet_connection_goes_directly_to_operator(api, ai, question):
    response = await api.post(PATH, headers=HEADERS, json={"question": question})

    assert response.status_code == 200
    assert response.json() == {"status": "needs_operator", "answer": None}
    ai.embed.assert_not_awaited()
    ai.complete.assert_not_awaited()


@pytest.mark.parametrize("question", [
    "Как найти инструкцию о том, как подключать шкаф?",
    "Как подключить шкаф к приложению?",
])
async def test_document_and_app_questions_still_use_knowledge_search(api, db_session, ai, question):
    await _faq(db_session)

    response = await api.post(PATH, headers=HEADERS, json={"question": question})

    assert response.status_code == 200
    assert response.json()["status"] == "answered"
    ai.embed.assert_awaited_once_with(question)


async def test_no_materials_returns_needs_operator_without_generation(api, ai):
    response = await api.post(PATH, headers=HEADERS, json={"question": "Как заказать доставку на Марс?"})

    assert response.status_code == 200
    assert response.json() == {"status": "needs_operator", "answer": None}
    ai.complete.assert_not_awaited()


async def test_only_restricted_attachment_returns_needs_operator(api, db_session, ai):
    await _kb(db_session)

    response = await api.post(PATH, headers=HEADERS, json={"question": QUESTION})

    assert response.status_code == 200
    assert response.json() == {"status": "needs_operator", "answer": None}
    ai.complete.assert_not_awaited()


async def test_published_article_uses_its_body_without_restricted_attachment(api, db_session, ai):
    await _kb(db_session, content=ANSWER)

    response = await api.post(PATH, headers=HEADERS, json={"question": QUESTION})

    assert response.status_code == 200
    assert response.json()["status"] == "answered"
    prompt = json.loads(ai.complete.call_args.args[1][0]["text"])
    assert prompt == {"question": QUESTION, "materials": [f"База знаний: Подключение шкафа\n{ANSWER}"]}


async def test_answer_can_use_a_passage_late_in_the_article(api, db_session, ai):
    article = await _kb(db_session, content=("Общая информация. " * 180) + "\n" + ANSWER)
    await bot_indexer.index_kb_article(db_session, article)

    response = await api.post(PATH, headers=HEADERS, json={"question": QUESTION})

    assert response.status_code == 200
    assert response.json() == {"status": "answered", "answer": ANSWER}
    materials = json.loads(ai.complete.call_args.args[1][0]["text"])["materials"]
    assert any(ANSWER in passage for passage in materials)
    assert all("Текст закрытого вложения" not in passage for passage in materials)


async def test_answer_can_use_an_open_attachment_on_an_article_without_body(api, db_session, ai, monkeypatch):
    await _index_public_file(db_session, monkeypatch)

    response = await api.post(PATH, headers=HEADERS, json={"question": QUESTION})

    assert response.status_code == 200
    assert response.json() == {"status": "answered", "answer": ANSWER}
    prompt = json.loads(ai.complete.call_args.args[1][0]["text"])
    assert prompt == {"question": QUESTION, "materials": [f"Документ: Подключение шкафа\n{ANSWER}"]}


@pytest.mark.parametrize("change", ["restricted", "removed", "replaced", "unpublished"])
async def test_indexed_attachment_is_checked_against_live_permissions(api, db_session, ai, monkeypatch, change):
    article, attachment = await _index_public_file(db_session, monkeypatch)
    if change == "restricted":
        attachment.requires_approval = True
    elif change == "removed":
        await db_session.delete(attachment)
    elif change == "replaced":
        attachment.file_url = "/static/files/new-manual.pdf"
    else:
        article.is_published = False
    await db_session.flush()

    response = await api.post(PATH, headers=HEADERS, json={"question": QUESTION})

    assert response.status_code == 200
    assert response.json() == {"status": "needs_operator", "answer": None}
    ai.complete.assert_not_awaited()


async def test_deleted_article_text_is_not_sent_from_stale_chunks(api, db_session, ai):
    article = await _kb(db_session, content=ANSWER)
    await bot_indexer.index_kb_article(db_session, article)
    article.content = "В этой статье пока нет инструкции."
    await db_session.flush()

    response = await api.post(PATH, headers=HEADERS, json={"question": QUESTION})

    assert response.status_code == 200
    assert response.json() == {"status": "needs_operator", "answer": None}
    ai.complete.assert_not_awaited()


async def test_unpublished_sources_are_not_used_even_if_indexed(api, db_session, ai):
    await _faq(db_session, published=False)
    await _kb(db_session, content=ANSWER, published=False)

    response = await api.post(PATH, headers=HEADERS, json={"question": QUESTION})

    assert response.status_code == 200
    assert response.json() == {"status": "needs_operator", "answer": None}
    ai.complete.assert_not_awaited()


@pytest.mark.parametrize("question", ["До какого числа гарантия на мой шкаф?", "Как заменить насос?"])
async def test_model_falls_back_when_materials_do_not_answer_the_question(api, db_session, ai, question):
    await _faq(db_session)
    ai.complete.return_value = "[[НУЖЕН_ОПЕРАТОР]]"

    response = await api.post(PATH, headers=HEADERS, json={"question": question})

    assert response.status_code == 200
    assert response.json() == {"status": "needs_operator", "answer": None}
    ai.complete.assert_awaited_once()


@pytest.mark.parametrize(
    ("answer", "evidence"),
    [
        ("Установите аватарку через вложения.", "В настройках профиля можно поменять имя."),
        ("В настройках профиля можно поменять имя.", "В настройках профиля можно поменять имя."),
        ("Установите аватарку через вложения.", "Загрузите аватарку в настройках профиля."),
    ],
)
async def test_nearby_profile_answer_does_not_ground_avatar_action(api, db_session, ai, answer, evidence):
    await _faq(db_session, question="Как поменять имя?", answer="В настройках профиля можно поменять имя.")
    ai.complete.return_value = _model_answer(answer, evidence)

    response = await api.post(PATH, headers=HEADERS, json={"question": "Как поставить аватарку?"})

    assert response.status_code == 200
    assert response.json() == {"status": "needs_operator", "answer": None}


async def test_avatar_answer_with_source_evidence_is_returned(api, db_session, ai):
    question = "Как поставить аватарку?"
    answer = "Откройте настройки профиля и загрузите фото профиля."
    await _faq(db_session, question=question, answer=answer)
    ai.complete.return_value = _model_answer(answer, answer)

    response = await api.post(PATH, headers=HEADERS, json={"question": question})

    assert response.status_code == 200
    assert response.json() == {"status": "answered", "answer": answer}


async def test_no_secret_is_rejected_before_search(api, ai):
    response = await api.post(PATH, json={"question": QUESTION})

    assert response.status_code == 403
    ai.embed.assert_not_awaited()
    ai.complete.assert_not_awaited()


@pytest.mark.parametrize("stage", ["embed", "complete"])
async def test_search_or_model_failure_returns_5xx(api, db_session, ai, stage, caplog):
    await _faq(db_session)
    getattr(ai, stage).side_effect = RuntimeError("AIAI.BY вернул HTTP 503: внутренние данные")

    response = await api.post(PATH, headers=HEADERS, json={"question": QUESTION})

    assert response.status_code == 503
    assert response.json() == {"detail": "Не удалось ответить на вопрос"}
    assert f"stage={'embedding' if stage == 'embed' else 'generation'}" in caplog.text
    assert "provider_http=503" in caplog.text
    assert "внутренние данные" not in caplog.text


async def test_non_voice_model_output_is_not_confirmed(api, db_session, ai):
    await _faq(db_session)
    ai.complete.return_value = "Первое. Второе. Третье. Четвёртое."

    response = await api.post(PATH, headers=HEADERS, json={"question": QUESTION})

    assert response.status_code == 200
    assert response.json() == {"status": "needs_operator", "answer": None}
