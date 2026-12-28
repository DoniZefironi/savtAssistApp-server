"""Публикация событий чата в event_bus для SSE.

Фасад над app.core.event_bus, чтобы chat_service.py, bot_service.py и
сервисы привязки ШУ не дублировали формат конверта события.
"""
from typing import Any

from app.core.event_bus import event_bus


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
