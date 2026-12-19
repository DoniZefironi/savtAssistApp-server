import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app.config import settings
from app.models.embedding import E5_EMBEDDING_DIM, EMBEDDING_DIM, Embedding
from app.models.faq_category import FaqCategory
from app.models.faq_entry import FaqEntry
from app.models.kb_article_attachment import KbArticleAttachment
from app.models.kbarticle import KbArticle
from app.models.kbcategory import KbCategory
from app.services import bot_indexer, yandex_service


PATH = "/internal/telephony/answer-question"
HEADERS = {"X-Telephony-Secret": "sip-test-secret"}
QUESTION = "Где найти инструкцию по подключению шкафа?"
FAQ_VARIANT = "Где посмотреть инструкцию по подключению шкафа?"
ANSWER = "Инструкция находится в разделе «Документы» приложения."
VECTOR = [1.0] + [0.0] * (EMBEDDING_DIM - 1)
E5_VECTOR = [1.0] + [0.0] * (E5_EMBEDDING_DIM - 1)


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


@pytest.mark.parametrize(("kind", "question", "expected"), [
    ("project", "Расскажи про безопасность", "Перед обслуживанием отключите питание шкафа."),
    ("cabinet", "Расскажи про автоматический режим АСУ",
     "В автоматическом режиме АСУ управляет насосами по сигналам датчиков уровня."),
])
async def test_confirmed_telephony_object_documents(
    kind, question, expected, api, db_session, ai, make_project, make_cabinet, make_document,
    monkeypatch, caplog,
):
    project = await make_project()
    if kind == "cabinet":
        monkeypatch.setattr(settings, "embedding_provider", "local")
        monkeypatch.setattr(yandex_service, "embed_document", AsyncMock(return_value=E5_VECTOR))
        ai.embed.return_value = E5_VECTOR
    cabinet = await make_cabinet(project_id=project.id)
    other_project = await make_project()
    other_cabinet = await make_cabinet(project_id=other_project.id)
    cabinet_doc = await make_document(cabinet_id=cabinet.id, allow_telephony_answers=True)
    project_doc = await make_document(project_id=project.id, allow_telephony_answers=True)
    cabinet_text = expected if kind == "cabinet" else "Дополнительный материал связанного ШУ."
    project_text = expected if kind == "project" else "Материал проекта вне области отдельного ШУ."
    other_docs = [
        await make_document(cabinet_id=other_cabinet.id, allow_telephony_answers=True),
        await make_document(cabinet_id=cabinet.id, allow_telephony_answers=False),
        await make_document(cabinet_id=cabinet.id, allow_telephony_answers=True, requires_approval=True),
        await make_document(cabinet_id=cabinet.id, allow_telephony_answers=True),
        await make_document(cabinet_id=cabinet.id, allow_telephony_answers=True),
    ]
    for doc, content in [
        (cabinet_doc, cabinet_text), (project_doc, project_text),
        *((doc, f"Исключённый материал {doc.id}.") for doc in other_docs),
    ]:
        monkeypatch.setattr(bot_indexer, "_extract_text", AsyncMock(return_value=content))
        await bot_indexer.index_document(db_session, doc)
    other_docs[-2].is_internal = True
    other_docs[-1].file_url = "/static/documents/replaced.pdf"
    await db_session.flush()

    ai.complete.return_value = _model_answer(expected, expected)
    object_id = project.id if kind == "project" else cabinet.id
    with caplog.at_level(logging.INFO, logger="app.services.telephony_service"):
        response = await api.post(PATH, headers=HEADERS, json={
            "question": question, "confirmed_object": {"kind": kind, "id": object_id},
        })

    assert response.status_code == 200
    assert response.json() == {"status": "answered", "answer": expected}
    messages = ai.complete.await_args.args[1]
    materials = json.loads(messages[0]["text"])["materials"]
    expected_texts = [cabinet_text, project_text] if kind == "project" else [cabinet_text]
    assert [item.partition("\n")[2] for item in materials] == expected_texts
    source_id = project_doc.id if kind == "project" else cabinet_doc.id
    assert f"source=document document_id={source_id}" in caplog.text
    assert expected not in caplog.text
    assert question not in caplog.text
    ai.embed.assert_awaited_once()


async def test_number_alone_cannot_scope_telephony_documents(
    api, db_session, ai, make_project, make_document, monkeypatch,
):
    project = await make_project(production_number="26_001")
    doc = await make_document(project_id=project.id, allow_telephony_answers=True)
    monkeypatch.setattr(bot_indexer, "_extract_text", AsyncMock(return_value=ANSWER))
    await bot_indexer.index_document(db_session, doc)

    response = await api.post(PATH, headers=HEADERS, json={
        "question": "Что написано в документах проекта 26_001?", "number": "26_001",
    })

    assert response.status_code == 200
    assert response.json() == {"status": "needs_operator", "answer": None}
    ai.complete.assert_not_awaited()


async def test_telephony_uses_exact_faq_when_scoped_documents_cannot_answer(
    api, db_session, ai, make_project, make_document, monkeypatch,
):
    project = await make_project()
    doc = await make_document(project_id=project.id, allow_telephony_answers=True)
    monkeypatch.setattr(bot_indexer, "_extract_text", AsyncMock(return_value="Устройство состоит из двух секций."))
    await bot_indexer.index_document(db_session, doc)
    await _faq(db_session, answer="Инструкция находится в карточке шкафа.")
    ai.complete.return_value = "[[НУЖЕН_ОПЕРАТОР]]"

    response = await api.post(PATH, headers=HEADERS, json={
        "question": QUESTION, "confirmed_object": {"kind": "project", "id": project.id},
    })

    assert response.status_code == 200
    assert response.json() == {"status": "answered", "answer": "Инструкция находится в карточке шкафа."}
    ai.complete.assert_awaited_once()


async def test_telephony_uses_public_kb_when_scoped_documents_cannot_answer(
    api, db_session, ai, make_project, make_document, monkeypatch, caplog,
):
    project = await make_project()
    doc = await make_document(project_id=project.id, allow_telephony_answers=True)
    monkeypatch.setattr(bot_indexer, "_extract_text", AsyncMock(return_value="Устройство состоит из двух секций."))
    await bot_indexer.index_document(db_session, doc)
    await bot_indexer.index_kb_article(db_session, await _kb(db_session, content=ANSWER))

    with caplog.at_level(logging.INFO, logger="app.services.telephony_service"):
        response = await api.post(PATH, headers=HEADERS, json={
            "question": FAQ_VARIANT, "confirmed_object": {"kind": "project", "id": project.id},
        })

    assert response.status_code == 200
    assert response.json() == {"status": "answered", "answer": ANSWER}
    assert "source=kb_article" in caplog.text
    assert ANSWER not in caplog.text
    ai.embed.assert_awaited_once()


async def test_exact_faq_for_telephony_does_not_require_embeddings(api, db_session, ai):
    question = "Почему авария осталась активной после квитирования?"
    answer = "Квитирование подтверждает просмотр сообщения. Авария остаётся активной."
    await _faq(db_session, question=question, answer=answer)
    ai.embed.side_effect = RuntimeError("AIAI.BY вернул HTTP 503")

    response = await api.post(
        PATH, headers=HEADERS,
        json={"question": "ПОЧЕМУ АВАРИЯ осталась активной после квитирования\n\nКонтекст для уточнений: ошибка F777"},
    )

    assert response.status_code == 200
    assert response.json() == {"status": "answered", "answer": answer}
    ai.embed.assert_not_awaited()
    ai.complete.assert_not_awaited()


async def test_local_reindex_preserves_cloud_vectors_and_can_be_repeated(api, db_session, ai, monkeypatch):
    await _faq(db_session)
    article, _ = await _index_public_file(db_session, monkeypatch)
    monkeypatch.setattr(settings, "embedding_provider", "local")
    monkeypatch.setattr(yandex_service, "embed_document", AsyncMock(return_value=E5_VECTOR))
    ai.embed.return_value = E5_VECTOR

    first = await bot_indexer.reindex_all(db_session, scope="knowledge")
    second = await bot_indexer.reindex_all(db_session, scope="knowledge")

    assert first == {"faq": 1, "kb_article": 1, "document": 0, "skipped": 0, "failed": 0}
    assert second["skipped"] == 2 and second["failed"] == 0
    embeddings = (await db_session.scalars(select(Embedding))).all()
    assert len(embeddings) == 6
    assert sum(row.embedding is not None and len(row.embedding) == 256 for row in embeddings) == 3
    assert sum(row.embedding_e5 is not None and len(row.embedding_e5) == 384 for row in embeddings) == 3
    assert any(row.source_id == article.id and row.meta.get("kb_part") == "attachment"
               and row.embedding_e5 is not None for row in embeddings)

    response = await api.post(PATH, headers=HEADERS, json={"question": FAQ_VARIANT})
    assert response.json() == {"status": "answered", "answer": ANSWER}
    ai.embed.assert_awaited_once_with(FAQ_VARIANT)

    monkeypatch.setattr(settings, "embedding_provider", "yandex")
    ai.embed.return_value = VECTOR
    rolled_back = await api.post(PATH, headers=HEADERS, json={"question": FAQ_VARIANT})
    assert rolled_back.json() == response.json()


@pytest.mark.parametrize("asked", [
    "Что означает код F743?",
    "Что за ошибка F7431?",
    "Что означает F743 у модели ATV3200?",
    "Какие сведения доступны для шкафа 25_125_23?",
])
async def test_hybrid_search_rejects_missing_or_partial_identifiers(api, db_session, ai, asked):
    await _kb(db_session, content="В шкафу 25_125_2 с приводом ATV320 указан код F743-2.")

    response = await api.post(PATH, headers=HEADERS, json={"question": asked})

    assert response.json() == {"status": "needs_operator", "answer": None}
    ai.complete.assert_not_awaited()


async def test_technical_answer_requires_supported_code_in_quoted_evidence(api, db_session, ai):
    evidence = "Код F743-2 означает срабатывание защиты."
    other = "Для обслуживания требуется инструкция."
    await _kb(db_session, content=f"{evidence} {other}")
    ai.complete.side_effect = [_model_answer(evidence, evidence), _model_answer(other, other)]

    request = {"question": "Объясните ошибку f743-2."}
    success = await api.post(PATH, headers=HEADERS, json=request)
    ungrounded = await api.post(PATH, headers=HEADERS, json=request)

    assert success.json() == {"status": "answered", "answer": evidence}
    assert ungrounded.json() == {"status": "needs_operator", "answer": None}


async def test_telephony_can_use_vibecode_without_changing_other_generation(api, db_session, ai, monkeypatch):
    evidence = "Квитирование отмечает просмотр сообщения."
    await _kb(db_session, content=evidence)
    monkeypatch.setattr(settings, "telephony_generation_provider", "vibecode")
    monkeypatch.setattr(settings, "telephony_vibecode_api_key", SecretStr("vibe-test-key"))

    def handle(request):
        assert str(request.url) == "https://vibecode.bitrix24.tech/v1/chat/completions"
        assert request.headers["X-Api-Key"] == "vibe-test-key"
        payload = json.loads(request.content)
        assert payload["stream"] is False
        assert evidence in payload["messages"][1]["content"]
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "stop", "message": {"content": _model_answer(evidence, evidence)}}],
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(yandex_service, "_get_client", lambda: client)
        response = await api.post(PATH, headers=HEADERS, json={"question": "Что значит квитирование?"})

    assert response.json() == {"status": "answered", "answer": evidence}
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

    if source in ("ambiguous", "formatted"):
        assert response.json() == {"status": "needs_operator", "answer": None}
        ai.embed.assert_not_awaited()
    else:
        assert response.status_code == 503
        ai.embed.assert_awaited_once_with(asked)
    ai.complete.assert_not_awaited()


async def test_answers_from_the_current_published_faq(api, db_session, ai):
    await _faq(db_session)

    response = await api.post(PATH, headers=HEADERS, json={"question": FAQ_VARIANT})

    assert response.status_code == 200
    assert response.json() == {"status": "answered", "answer": ANSWER}
    ai.embed.assert_awaited_once_with(FAQ_VARIANT)
    prompt = json.loads(ai.complete.call_args.args[1][0]["text"])
    assert prompt == {"question": FAQ_VARIANT, "materials": [f"FAQ: {QUESTION}\n{ANSWER}"]}


async def test_phone_prompt_explains_where_to_find_app_sections(api, db_session, ai):
    await _faq(db_session)
    answer = (
        "В мобильном приложении Savt Assist откройте карточку вашего шкафа и перейдите в раздел «Документы»."
    )
    ai.complete.return_value = _model_answer(answer)

    response = await api.post(PATH, headers=HEADERS, json={"question": FAQ_VARIANT})

    assert response.status_code == 200
    assert response.json() == {"status": "answered", "answer": answer}
    system = ai.complete.call_args.args[0]
    assert "явно назови мобильное приложение Savt Assist" in system
    assert "Упоминай приложение только когда ответ" in system


async def test_exact_phone_faq_names_the_app_without_generation(api, db_session, ai):
    await _faq(db_session)

    response = await api.post(PATH, headers=HEADERS, json={"question": QUESTION})

    assert response.json() == {
        "status": "answered",
        "answer": "Инструкция находится в разделе «Документы» мобильного приложения Savt Assist.",
    }
    ai.embed.assert_not_awaited()
    ai.complete.assert_not_awaited()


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

    response = await api.post(PATH, headers=HEADERS, json={"question": FAQ_VARIANT})

    assert response.status_code == 503
    assert response.json() == {"detail": "Не удалось ответить на вопрос"}
    assert f"stage={'embedding' if stage == 'embed' else 'generation'}" in caplog.text
    assert "provider_http=503" in caplog.text
    assert "внутренние данные" not in caplog.text


async def test_non_voice_model_output_is_not_confirmed(api, db_session, ai):
    await _faq(db_session)
    ai.complete.return_value = "Первое. Второе. Третье. Четвёртое."

    response = await api.post(PATH, headers=HEADERS, json={"question": FAQ_VARIANT})

    assert response.status_code == 200
    assert response.json() == {"status": "needs_operator", "answer": None}


async def test_confirmed_project_number_in_question_does_not_block_project_documents(
    api, db_session, ai, make_project, make_document, monkeypatch,
):
    project = await make_project(production_number="26_001")
    child = await make_project(production_number="26_001_1", parent_project_id=project.id)
    doc = await make_document(project_id=child.id, allow_telephony_answers=True)
    chunk = "Автоматический режим | АСУ управляет насосами (см. п. 3.2 и рис. 1) при коде E36."
    monkeypatch.setattr(bot_indexer, "_extract_text", AsyncMock(return_value=chunk))
    await bot_indexer.index_document(db_session, doc)

    answer = "В автоматическом режиме АСУ управляет насосами, см. п. 3.2 и рис. 1. Код E36 указывает на срабатывание."
    evidence = "Автоматический режим АСУ управляет насосами (см. п. 3.2 и рис. 1) при коде E36."
    ai.complete.return_value = _model_answer(answer, evidence)

    response = await api.post(PATH, headers=HEADERS, json={
        "question": "По объекту 26.001 что происходит при ошибке Е36?",
        "confirmed_object": {"kind": "project", "id": project.id},
    })

    assert response.status_code == 200
    assert response.json() == {"status": "answered", "answer": answer}


def test_evidence_matches_handles_pdf_temperature_units_and_ellipsis():
    from app.services.telephony_service import _evidence_matches

    pdf_chunk = (
        "Температура окружающего воздуха – от 0С до +40С; относительная влажность 45-95 %. "
        "Условия хранения соответствуют группе 1 (Л) по ГОСТ 15150. "
        "1. Удалить пыль с внешней поверхности шкафа с помощью ветоши или щётки-смётки.\n"
        "2. Протереть экран, если это необходимо."
    )
    assert _evidence_matches("температура окружающего воздуха от 0 °C до +40 °C", pdf_chunk)
    assert _evidence_matches("от 0 °С до +40 °С ... группе 1 (Л) по ГОСТ 15150", pdf_chunk)
    assert _evidence_matches(
        "Удалить пыль с внешней поверхности шкафа с помощью ветоши или щётки-смётки. "
        "Протереть экран, если это необходимо.",
        pdf_chunk,
    )
    assert not _evidence_matches("температура хранения от -20 °C до +60 °C", pdf_chunk)
