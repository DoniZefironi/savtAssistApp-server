import asyncio
import base64
import io
import ipaddress
import logging
import math
import wave

import httpx

from app.config import settings
from app.models.embedding import EMBEDDING_DIM

logger = logging.getLogger(__name__)


def _is_local_host(host: str) -> bool:
    normalized = host.strip("[]").lower()
    if normalized == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(normalized)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback


async def _post(client: httpx.AsyncClient, path: str, **kwargs) -> dict:
    key = settings.aiai_api_key.get_secret_value().strip()
    if not key:
        raise RuntimeError("AIAI_API_KEY не задан")
    try:
        url = httpx.URL(settings.aiai_base_url)
    except httpx.InvalidURL:
        raise RuntimeError("Некорректный AIAI_BASE_URL") from None
    valid_scheme = url.scheme == "https" or (
        url.scheme == "http" and bool(url.host) and _is_local_host(url.host)
    )
    if not valid_scheme or not url.host or url.userinfo or url.query or url.fragment:
        raise RuntimeError(
            "Для AIAI_BASE_URL нужен HTTPS-адрес (или HTTP для локальной сети) без параметров"
        )
    try:
        response = await client.post(
            f"{str(url).rstrip('/')}/{path}", headers={"Authorization": f"Bearer {key}"}, **kwargs,
        )
    except httpx.RequestError:
        raise RuntimeError("Не удалось получить ответ AIAI.BY") from None
    if not response.is_success:
        logger.warning("AIAI.BY %s вернул HTTP %s: %s", path, response.status_code, response.text[:300])
        raise RuntimeError(f"AIAI.BY вернул HTTP {response.status_code}")
    try:
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError
    except ValueError:
        raise RuntimeError("AIAI.BY вернул некорректный JSON") from None
    return data


async def embed(client: httpx.AsyncClient, text: str) -> list[float]:
    data = await _post(client, "embeddings", json={
        "model": settings.aiai_embedding_model, "input": text, "dimensions": EMBEDDING_DIM,
    })
    try:
        vector = data["data"][0]["embedding"]
        if (
            not isinstance(vector, list) or len(vector) != EMBEDDING_DIM
            or any(not isinstance(v, (int, float)) or not math.isfinite(v) for v in vector)
        ):
            raise ValueError
    except (IndexError, KeyError, TypeError, ValueError, OverflowError):
        raise RuntimeError("AIAI.BY вернул некорректный эмбеддинг") from None
    return vector


async def _completion(
    client: httpx.AsyncClient, messages: list[dict], max_tokens: int, *, temperature: float = 0.3,
) -> str:
    data = await _post(client, "chat/completions", timeout=60, json={
        "model": settings.aiai_model, "messages": messages,
        "temperature": temperature, "max_tokens": max_tokens,
    })
    try:
        choice = data["choices"][0]
        text = choice["message"]["content"].strip()
        if choice["finish_reason"] != "stop" or not text:
            raise ValueError
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        raise RuntimeError("AIAI.BY вернул неполный или некорректный ответ") from None
    return text


def _normalize_chat_messages(prompt: str, messages: list[dict]) -> list[dict]:
    """Приводит историю к строгому чередованию user/assistant/user/... после system.
    Нужно для моделей со строгим chat-template (например, Gemma 3 в llama.cpp):
    подряд идущие сообщения одной роли склеиваются, а ведущие сообщения assistant
    (из обрезанного окна истории или автоприветствия) отбрасываются."""
    chat: list[dict] = [{"role": "system", "content": prompt}] if prompt else []
    turns: list[dict] = []
    for msg in messages:
        text = str(msg.get("text") or "").strip()
        if not text:
            continue
        role = "assistant" if msg.get("role") == "assistant" else "user"
        if not turns and role == "assistant":
            continue
        if turns and turns[-1]["role"] == role:
            turns[-1]["content"] = f"{turns[-1]['content']}\n\n{text}"
        else:
            turns.append({"role": role, "content": text})
    chat.extend(turns)
    return chat


async def complete(client: httpx.AsyncClient, prompt: str, messages: list[dict]) -> str:
    chat = _normalize_chat_messages(prompt, messages)
    return await _completion(client, chat, 2000)


async def analyze_image(
    client: httpx.AsyncClient, image: bytes, prompt: str, mime_type: str,
) -> str:
    b64 = base64.b64encode(image).decode("ascii")
    content = [
        {"type": "text", "text": prompt},
        {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{b64}"}},
    ]
    return await _completion(
        client, [{"role": "user", "content": content}], 3000, temperature=0.1,
    )


async def transcribe(
    client: httpx.AsyncClient, audio: bytes, format: str, sample_rate_hertz: int | None,
) -> str:
    if format == "lpcm":
        if not sample_rate_hertz or not audio or len(audio) % 2:
            raise RuntimeError("Некорректный формат PCM")
        with io.BytesIO() as buffer:
            with wave.open(buffer, "wb") as wav:
                wav.setparams((1, 2, sample_rate_hertz, 0, "NONE", "not compressed"))
                wav.writeframes(audio)
            audio = buffer.getvalue()
        filename, mime = "voice.wav", "audio/wav"
    elif format == "mp3":
        filename, mime = "voice.mp3", "audio/mpeg"
    elif format == "oggopus":
        filename, mime = "voice.ogg", "audio/ogg"
    else:
        raise RuntimeError("Неподдерживаемый формат голосового сообщения")
    data = await _post(
        client, "audio/transcriptions", timeout=90,
        data={"model": settings.aiai_stt_model, "language": "ru", "response_format": "json"},
        files={"file": (filename, audio, mime)},
    )
    text = data.get("text")
    if not isinstance(text, str):
        raise RuntimeError("AIAI.BY вернул некорректную расшифровку")
    return text.strip()


async def ocr_image(image: bytes) -> str:
    try:
        proc = await asyncio.create_subprocess_exec(
            "tesseract", "stdin", "stdout", "-l", "rus+eng",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        raise RuntimeError("Не удалось запустить Tesseract") from None
    try:
        async with asyncio.timeout(60):
            stdout, _ = await proc.communicate(image)
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.communicate()
    if proc.returncode:
        raise RuntimeError("Tesseract не смог прочитать изображение")
    return stdout.decode("utf-8").strip()
