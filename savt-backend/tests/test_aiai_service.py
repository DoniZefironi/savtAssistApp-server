import json

import httpx
import pytest
from pydantic import SecretStr

from app.config import settings
from app.services import yandex_service


@pytest.mark.asyncio
async def test_aiai_provider_uses_a_single_index_for_documents_and_queries(monkeypatch):
    requests = []

    def respond(request):
        assert request.url.host == "api.aiai.by"
        assert request.headers["Authorization"] == "Bearer test-key"
        body = json.loads(request.content)
        requests.append(body)
        assert request.url.path == "/v1/embeddings"
        assert body["model"] == "text-embedding-3-small" and body["dimensions"] == 256
        return httpx.Response(200, json={"data": [{"embedding": [0.1] * 256}]})

    monkeypatch.setattr(settings, "ai_provider", "aiai")
    monkeypatch.setattr(settings, "aiai_api_key", SecretStr("test-key"))
    monkeypatch.setattr(yandex_service, "_QUERY_CACHE", {})
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(yandex_service, "_get_client", lambda: client)
        assert len(await yandex_service.embed_document("Документ")) == 256
        assert len(await yandex_service.embed_query("Вопрос")) == 256
        assert await yandex_service.embed_query("Вопрос") == [0.1] * 256
    assert [r["input"] for r in requests] == ["Документ", "Вопрос"]
    assert settings.knowledge_index == "aiai:text-embedding-3-small"


@pytest.mark.asyncio
async def test_aiai_completes_answers_and_recognizes_long_audio_without_storage(monkeypatch):
    def respond(request):
        assert request.url.host == "api.aiai.by"
        if request.url.path == "/v1/chat/completions":
            assert json.loads(request.content)["messages"][1]["content"] == "Вопрос"
            return httpx.Response(200, json={"choices": [{
                "finish_reason": "stop", "message": {"content": "Ответ"},
            }]})
        assert request.url.path == "/v1/audio/transcriptions"
        assert b"voice.ogg" in request.content
        return httpx.Response(200, json={"text": "Голосовая реплика"})

    monkeypatch.setattr(settings, "ai_provider", "aiai")
    monkeypatch.setattr(settings, "aiai_api_key", SecretStr("test-key"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(yandex_service, "_get_client", lambda: client)
        messages = [{"role": "user", "text": "Вопрос"}]
        assert await yandex_service.complete("Инструкция", messages) == "Ответ"
        assert await yandex_service.transcribe_voice_long(b"synthetic audio") == "Голосовая реплика"


@pytest.mark.asyncio
async def test_aiai_allows_private_lan_http_and_rejects_public_http(monkeypatch):
    def respond(request):
        assert str(request.url) == "http://10.1.0.93:8090/v1/chat/completions"
        return httpx.Response(200, json={"choices": [{
            "finish_reason": "stop", "message": {"content": "Локальный ответ"},
        }]})

    monkeypatch.setattr(settings, "ai_provider", "aiai")
    monkeypatch.setattr(settings, "aiai_api_key", SecretStr("local-key"))
    monkeypatch.setattr(settings, "aiai_base_url", "http://10.1.0.93:8090/v1")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(yandex_service, "_get_client", lambda: client)
        assert await yandex_service.complete("Инструкция", [{"role": "user", "text": "Тест"}]) == "Локальный ответ"

    monkeypatch.setattr(settings, "aiai_base_url", "http://api.aiai.by/v1")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(yandex_service, "_get_client", lambda: client)
        with pytest.raises(RuntimeError, match="HTTPS"):
            await yandex_service.complete("Инструкция", [{"role": "user", "text": "Тест"}])


@pytest.mark.asyncio
async def test_aiai_complete_normalizes_alternating_roles_for_strict_templates(monkeypatch):
    sent_messages = []

    def respond(request):
        sent_messages.append(json.loads(request.content)["messages"])
        return httpx.Response(200, json={"choices": [{
            "finish_reason": "stop", "message": {"content": "Ок"},
        }]})

    monkeypatch.setattr(settings, "ai_provider", "aiai")
    monkeypatch.setattr(settings, "aiai_api_key", SecretStr("local-key"))
    monkeypatch.setattr(settings, "aiai_base_url", "http://10.1.0.93:8090/v1")
    history = [
        {"role": "assistant", "text": "Здравствуйте!"},
        {"role": "user", "text": "Первый вопрос"},
        {"role": "user", "text": "Уточнение"},
        {"role": "assistant", "text": "Ответ 1"},
        {"role": "assistant", "text": "Ответ 2"},
        {"role": "user", "text": "Итоговый вопрос"},
    ]
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(yandex_service, "_get_client", lambda: client)
        assert await yandex_service.complete("Промпт", history) == "Ок"

    assert sent_messages == [[
        {"role": "system", "content": "Промпт"},
        {"role": "user", "content": "Первый вопрос\n\nУточнение"},
        {"role": "assistant", "content": "Ответ 1\n\nОтвет 2"},
        {"role": "user", "content": "Итоговый вопрос"},
    ]]
