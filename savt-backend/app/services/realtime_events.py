"""Публикация событий в event_bus для SSE и WebSocket.

Фасад над app.core.event_bus, чтобы сервисы не дублировали формат конвертов
и имена каналов. Все публикации единого потока обновлений админ-панели
(admin_updates / admin_audit / admin_notifications:{user_id}) выполняются
best-effort и никогда не ломают основную транзакцию/ответ.
"""
import logging
from typing import Any

from app.core.event_bus import event_bus

_log = logging.getLogger(__name__)

ADMIN_UPDATES_CHANNEL = "admin_updates"
ADMIN_AUDIT_CHANNEL = "admin_audit"


def admin_notifications_channel(user_id: int) -> str:
    return f"admin_notifications:{user_id}"


async def _safe_publish(channel: str, event: dict[str, Any]) -> None:
    try:
        await event_bus.publish(channel, event)
    except Exception:
        _log.warning("realtime_events: не удалось опубликовать %s в канал %s", event.get("type"), channel, exc_info=True)


async def publish_admin_update(event_type: str, data: dict[str, Any]) -> None:
    await _safe_publish(ADMIN_UPDATES_CHANNEL, {"type": event_type, "data": data})


async def publish_projects_changed(project_id: int | None = None) -> None:
    await publish_admin_update("projects.changed", {"project_id": project_id})


async def publish_cabinets_changed(
    cabinet_id: int | None = None,
    project_id: int | None = None,
) -> None:
    await publish_admin_update(
        "cabinets.changed",
        {"cabinet_id": cabinet_id, "project_id": project_id},
    )


async def publish_documents_changed(
    document_id: int | None = None,
    cabinet_id: int | None = None,
    project_id: int | None = None,
) -> None:
    await publish_admin_update(
        "documents.changed",
        {"document_id": document_id, "cabinet_id": cabinet_id, "project_id": project_id},
    )


async def publish_photos_changed(
    photo_id: int | None = None,
    cabinet_id: int | None = None,
    project_id: int | None = None,
) -> None:
    await publish_admin_update(
        "photos.changed",
        {"photo_id": photo_id, "cabinet_id": cabinet_id, "project_id": project_id},
    )


async def publish_requests_changed(
    kind: str,
    request_id: int | None = None,
    *,
    cabinet_id: int | None = None,
    project_id: int | None = None,
) -> None:
    await publish_admin_update(
        "requests.changed",
        {"kind": kind, "id": request_id, "cabinet_id": cabinet_id, "project_id": project_id},
    )


async def publish_reclamations_changed(reclamation_id: int | None = None) -> None:
    await publish_admin_update("reclamations.changed", {"reclamation_id": reclamation_id})


async def publish_users_changed(
    user_id: int | None = None,
    *,
    project_id: int | None = None,
    cabinet_id: int | None = None,
) -> None:
    await publish_admin_update(
        "users.changed",
        {"user_id": user_id, "project_id": project_id, "cabinet_id": cabinet_id},
    )


async def publish_kb_changed(article_id: int | None = None) -> None:
    await publish_admin_update("kb.changed", {"article_id": article_id})


async def publish_faq_changed() -> None:
    await publish_admin_update("faq.changed", {})


async def publish_tags_changed(scope: str | None = None) -> None:
    await publish_admin_update("tags.changed", {"scope": scope})


async def publish_registers_changed(cabinet_id: int | None = None) -> None:
    await publish_admin_update("registers.changed", {"cabinet_id": cabinet_id})


async def publish_settings_changed() -> None:
    await publish_admin_update("settings.changed", {})


async def publish_notification_changed(user_id: int) -> None:
    await _safe_publish(
        admin_notifications_channel(user_id),
        {"type": "notification.changed", "data": {"user_id": user_id}},
    )


async def publish_audit_created() -> None:
    await _safe_publish(ADMIN_AUDIT_CHANNEL, {"type": "audit.created", "data": {}})


async def publish_message_created(chat_id: int, message: dict[str, Any]) -> None:
    await _publish_chat_event(chat_id, "message.created", message)


async def publish_message_updated(chat_id: int, message: dict[str, Any]) -> None:
    await _publish_chat_event(chat_id, "message.updated", message)


async def publish_message_deleted(chat_id: int, message_id: int) -> None:
    await _publish_chat_event(chat_id, "message.deleted", {"id": message_id})


async def publish_reaction_changed(chat_id: int, message_id: int) -> None:
    await _publish_chat_event(chat_id, "message.reaction_changed", {"id": message_id})


async def publish_messages_read(chat_id: int, message_ids: list[int], reader_id: int) -> None:
    await _publish_chat_event(
        chat_id, "message.read", {"message_ids": message_ids, "reader_id": reader_id},
    )


async def publish_message_pinned(chat_id: int, message_id: int) -> None:
    await _publish_chat_event(chat_id, "message.pinned", {"id": message_id})


async def publish_message_unpinned(chat_id: int, message_id: int) -> None:
    await _publish_chat_event(chat_id, "message.unpinned", {"id": message_id})


async def publish_chat_typing(
    chat_id: int,
    *,
    active: bool,
    user_id: int | None,
    sender_name: str,
    sender_role: str,
    chat_owner_id: int | None = None,
    is_notes: bool = False,
) -> None:
    envelope = {
        "type": "chat.typing",
        "chat_id": chat_id,
        "data": {
            "active": active,
            "user_id": user_id,
            "sender_name": sender_name,
            "sender_role": sender_role,
        },
    }
    await event_bus.publish(f"chat:{chat_id}", envelope)
    if not is_notes:
        await event_bus.publish("operator_chats", envelope)
    if chat_owner_id is not None:
        await event_bus.publish(f"user_chats:{chat_owner_id}", envelope)


async def publish_bot_typing(chat_id: int, active: bool, *, chat_owner_id: int | None = None) -> None:
    # Сохраняем старое событие bot.typing для обратной совместимости с текущими клиентами
    # и дублируем в единое chat.typing (включая каналы списка чатов).
    await _publish_chat_event(chat_id, "bot.typing", {"active": active, "sender_name": "Ася"})
    await publish_chat_typing(
        chat_id,
        active=active,
        user_id=None,
        sender_name="Ася",
        sender_role="bot",
        chat_owner_id=chat_owner_id,
        is_notes=False,
    )


async def publish_chat_updated(
    chat_id: int,
    chat_summary: dict[str, Any],
    *,
    notify_operators: bool = True,
    notify_owner: bool = True,
) -> None:
    await _publish_chat_list_event(
        "chat.updated",
        chat_id,
        chat_summary,
        notify_operators=notify_operators,
        notify_owner=notify_owner,
    )


async def publish_chat_created(
    chat_id: int,
    chat_summary: dict[str, Any],
    *,
    notify_operators: bool = True,
    notify_owner: bool = True,
) -> None:
    await _publish_chat_list_event(
        "chat.created",
        chat_id,
        chat_summary,
        notify_operators=notify_operators,
        notify_owner=notify_owner,
    )


async def publish_chat_deleted(
    chat_id: int,
    *,
    chat_owner_id: int | None = None,
    is_notes: bool = False,
) -> None:
    envelope = {"type": "chat.deleted", "chat_id": chat_id, "data": {"id": chat_id}}
    await event_bus.publish(f"chat:{chat_id}", envelope)
    if not is_notes:
        await event_bus.publish("operator_chats", envelope)
    if chat_owner_id is not None:
        await event_bus.publish(f"user_chats:{chat_owner_id}", envelope)


async def publish_chat_cleared(chat_id: int, chat_summary: dict[str, Any]) -> None:
    await _publish_chat_event(chat_id, "chat.cleared", {"id": chat_id})
    await publish_chat_updated(chat_id, chat_summary)


async def _publish_chat_list_event(
    event_type: str,
    chat_id: int,
    chat_summary: dict[str, Any],
    *,
    notify_operators: bool = True,
    notify_owner: bool = True,
) -> None:
    envelope = {"type": event_type, "chat_id": chat_id, "data": chat_summary}
    # Личные заметки ("notes") операторам не видны — их обновления не должны
    # попадать в общий операторский канал ни при каких обстоятельствах.
    if notify_operators and chat_summary.get("chat_type") != "notes":
        await event_bus.publish("operator_chats", envelope)
    # Владелец чата получает события через свой персональный канал (мобильное
    # приложение, см. user_events.py). chat_summary всегда несёт user_id.
    if notify_owner:
        user_id = chat_summary.get("user_id")
        if user_id is not None:
            await event_bus.publish(f"user_chats:{user_id}", envelope)


async def _publish_chat_event(chat_id: int, event_type: str, data: dict[str, Any]) -> None:
    await event_bus.publish(f"chat:{chat_id}", {
        "type": event_type, "chat_id": chat_id, "data": data,
    })


# Сигнал участникам проекта, что появился новый ШУ — без него мобильный клиент
# узнаёт об этом только при следующем самостоятельном рефетче GET /cabinets
# (см. README, раздел Realtime). Минимальный payload: сам список ШУ у каждого
# пользователя свой (персонализация, unread), поэтому клиент перезапрашивает
# его через REST, а не получает готовым в событии.
async def publish_cabinet_created(cabinet_id: int, project_id: int, user_ids: list[int]) -> None:
    envelope = {"type": "cabinet.created", "cabinet_id": cabinet_id, "project_id": project_id}
    for user_id in user_ids:
        await event_bus.publish(f"user_cabinets:{user_id}", envelope)


# Канал общий для мобильного WS (/user-events/cabinets/{id}/telemetry) и
# операторского SSE (/operator/events/cabinets/{id}/telemetry) — та же схема,
# что у "chat:{id}" выше. Минимальный payload: сам список решает, что показать
# (фильтр по названным регистрам и т.п.), поэтому клиент по сигналу просто
# перезапрашивает GET /cabinets/{id}/telemetry, а не получает событие целиком.
async def publish_telemetry_event(cabinet_id: int, event_id: int) -> None:
    await event_bus.publish(f"cabinet_telemetry:{cabinet_id}", {
        "type": "telemetry.created", "cabinet_id": cabinet_id, "event_id": event_id,
    })
