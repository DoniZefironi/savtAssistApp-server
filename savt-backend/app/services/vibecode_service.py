import httpx

from app.config import settings


async def complete(client: httpx.AsyncClient, instructions: str, prompt: str) -> str:
    key = settings.telephony_vibecode_api_key.get_secret_value().strip()
    if not key:
        raise RuntimeError("TELEPHONY_VIBECODE_API_KEY не задан")
    try:
        response = await client.post(
            "https://vibecode.bitrix24.tech/v1/chat/completions",
            headers={"X-Api-Key": key},
            json={
                "model": settings.telephony_vibecode_model,
                "messages": [
                    {"role": "system", "content": instructions},
                    {"role": "user", "content": prompt},
                ],
                "temperature": 0.1,
                "max_tokens": 500,
                "stream": False,
            },
            timeout=httpx.Timeout(7, connect=2),
        )
    except httpx.RequestError:
        raise RuntimeError("Не удалось получить ответ Вайбкода") from None
    if not response.is_success:
        raise RuntimeError(f"Вайбкод вернул HTTP {response.status_code}")
    try:
        choice = response.json()["choices"][0]
        text = choice["message"]["content"]
        if not isinstance(text, str) or not text.strip() or choice["finish_reason"] != "stop":
            raise ValueError
    except (IndexError, KeyError, TypeError, ValueError):
        raise RuntimeError("Вайбкод вернул неполный или некорректный ответ") from None
    return text
