"""In-memory трекер индикации набора текста ("печатает...") для всех участников чата.

Работает в рамках одного процесса uvicorn — по той же схеме, что event_bus и
_BOT_PENDING_COUNT. Хранит активных печатающих по chat_id/user_id с серверным
TTL (TYPING_TTL_SECONDS): если клиент прислал active=True и пропал со связи
(закрыл вкладку/приложение без active=False), сервер сам снимет индикацию и
опубликует chat.typing с active=False.
"""
import asyncio
import logging
import time
from dataclasses import dataclass

from app.services.realtime_events import publish_chat_typing

logger = logging.getLogger(__name__)

# Через сколько секунд без повторного сигнала active=True считаем, что
# пользователь перестал печатать
TYPING_TTL_SECONDS = 6.0

# Не чаще чем раз в столько секунд перепубликуем повторный active=True
# (keepalive при длинном наборе), чтобы нажатия клавиш не флудили event_bus
TYPING_KEEPALIVE_INTERVAL_SECONDS = 2.5


@dataclass
class _TypingEntry:
    chat_id: int
    user_id: int
    sender_name: str
    sender_role: str
    chat_owner_id: int | None
    is_notes: bool
    last_published_at: float
    expires_at: float
    expire_task: asyncio.Task | None = None


_ACTIVE: dict[int, dict[int, _TypingEntry]] = {}


def _schedule_expire(entry: _TypingEntry, ttl_seconds: float) -> None:
    if entry.expire_task is not None:
        entry.expire_task.cancel()

    async def _expire() -> None:
        try:
            await asyncio.sleep(ttl_seconds)
        except asyncio.CancelledError:
            return
        chat_map = _ACTIVE.get(entry.chat_id)
        if chat_map is None or chat_map.get(entry.user_id) is not entry:
            return
        chat_map.pop(entry.user_id, None)
        if not chat_map:
            _ACTIVE.pop(entry.chat_id, None)
        try:
            await publish_chat_typing(
                entry.chat_id,
                active=False,
                user_id=entry.user_id,
                sender_name=entry.sender_name,
                sender_role=entry.sender_role,
                chat_owner_id=entry.chat_owner_id,
                is_notes=entry.is_notes,
            )
        except Exception:
            logger.exception("Failed to publish expired chat.typing for chat %s", entry.chat_id)

    entry.expire_task = asyncio.create_task(_expire())


async def set_typing(
    chat_id: int,
    user_id: int,
    sender_name: str,
    sender_role: str,
    *,
    active: bool,
    chat_owner_id: int | None = None,
    is_notes: bool = False,
    ttl_seconds: float = TYPING_TTL_SECONDS,
) -> None:
    if not active:
        await clear_typing(chat_id, user_id)
        return

    now = time.monotonic()
    chat_map = _ACTIVE.setdefault(chat_id, {})
    existing = chat_map.get(user_id)

    if existing is not None:
        existing.sender_name = sender_name
        existing.sender_role = sender_role
        existing.chat_owner_id = chat_owner_id
        existing.is_notes = is_notes
        existing.expires_at = now + ttl_seconds
        _schedule_expire(existing, ttl_seconds)
        if now - existing.last_published_at < TYPING_KEEPALIVE_INTERVAL_SECONDS:
            return
        existing.last_published_at = now
        await publish_chat_typing(
            chat_id,
            active=True,
            user_id=user_id,
            sender_name=sender_name,
            sender_role=sender_role,
            chat_owner_id=chat_owner_id,
            is_notes=is_notes,
        )
        return

    entry = _TypingEntry(
        chat_id=chat_id,
        user_id=user_id,
        sender_name=sender_name,
        sender_role=sender_role,
        chat_owner_id=chat_owner_id,
        is_notes=is_notes,
        last_published_at=now,
        expires_at=now + ttl_seconds,
    )
    chat_map[user_id] = entry
    _schedule_expire(entry, ttl_seconds)
    await publish_chat_typing(
        chat_id,
        active=True,
        user_id=user_id,
        sender_name=sender_name,
        sender_role=sender_role,
        chat_owner_id=chat_owner_id,
        is_notes=is_notes,
    )


async def clear_typing(chat_id: int, user_id: int) -> None:
    chat_map = _ACTIVE.get(chat_id)
    if not chat_map:
        return
    entry = chat_map.pop(user_id, None)
    if entry is None:
        return
    if not chat_map:
        _ACTIVE.pop(chat_id, None)
    if entry.expire_task is not None:
        entry.expire_task.cancel()
    await publish_chat_typing(
        chat_id,
        active=False,
        user_id=entry.user_id,
        sender_name=entry.sender_name,
        sender_role=entry.sender_role,
        chat_owner_id=entry.chat_owner_id,
        is_notes=entry.is_notes,
    )


def active_typing_events(chat_id: int, *, exclude_user_id: int | None = None) -> list[dict]:
    """Снимок активных печатающих в чате для отправки сразу при подключении к WS/SSE."""
    chat_map = _ACTIVE.get(chat_id)
    if not chat_map:
        return []
    now = time.monotonic()
    events: list[dict] = []
    for uid, entry in list(chat_map.items()):
        if entry.expires_at <= now:
            continue
        if exclude_user_id is not None and uid == exclude_user_id:
            continue
        events.append({
            "type": "chat.typing",
            "chat_id": chat_id,
            "data": {
                "active": True,
                "user_id": entry.user_id,
                "sender_name": entry.sender_name,
                "sender_role": entry.sender_role,
            },
        })
    return events


def reset_all() -> None:
    """Сбрасывает все активные таймеры и записи (для изоляции тестов)."""
    for chat_map in _ACTIVE.values():
        for entry in chat_map.values():
            if entry.expire_task is not None:
                entry.expire_task.cancel()
    _ACTIVE.clear()
