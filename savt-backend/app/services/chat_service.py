import asyncio
import logging
from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.background import spawn
from app.core.exceptions import AlreadyExistsError, NotFoundError, PermissionDeniedError
from app.models.chat import Chat
from app.models.message import Message
from app.repositories.chat import (
    ChatPinRepository, ChatRepository, ChatSettingsRepository, MessageRepository, PinnedChatRepository,
)
from app.services import typing_service
from app.services.realtime_events import (
    publish_bot_typing,
    publish_chat_cleared,
    publish_chat_created,
    publish_chat_deleted,
    publish_chat_updated,
    publish_message_created,
    publish_message_deleted,
    publish_message_pinned,
    publish_message_unpinned,
    publish_message_updated,
    publish_messages_read,
    publish_reaction_changed,
)
from app.schemas.chat import (
    AttachmentOut,
    ChatAttachmentOut,
    ChatListOut,
    ChatOut,
    ChatSettingsIn,
    ChatSettingsOut,
    MessageCreateIn,
    MessageOut,
    MessageSearchOut,
    ReactionOut,
)

MAX_PINS_PER_CHAT = 10
logger = logging.getLogger(__name__)

_BOT_CHAT_LOCKS: dict[int, asyncio.Lock] = {}
_BOT_PENDING_COUNT: dict[int, int] = {}

_ATTACHMENT_PREVIEW_LABELS: dict[str, str] = {
    "image": "Фото",
    "video": "Видео",
    "voice": "Голосовое сообщение",
    "document": "Файл",
    "file": "Файл",
    "location": "Геолокация",
}


def _message_preview_text(msg: Message | None, attachments: list | None = None) -> str | None:
    if msg is None:
        return None
    if msg.deleted_at:
        return "Сообщение удалено"
    if msg.text:
        return msg.text
    if attachments:
        att_type = getattr(attachments[0], "attachment_type", None)
        return _ATTACHMENT_PREVIEW_LABELS.get(att_type or "", "Вложение")
    return None


def is_bot_thinking(chat_id: int) -> bool:
    """True, пока бот обрабатывает сообщение в этом чате (Vision + RAG + LLM)."""
    return _BOT_PENDING_COUNT.get(chat_id, 0) > 0


def _schedule_attachment_cleanup(file_urls: list[str]) -> None:
    """Фоновая best-effort зачистка файлов вложений после жёсткого удаления
    чата — CASCADE в БД уже убрал строки, но сами файлы на диске никто не
    трогал (см. ChatService.delete_chat/operator_delete_chat).

    Стираются только файлы, на которые больше ничего не ссылается: клиент мог приложить к
    сообщению ссылку на документ, фото или вложение базы знаний, и удаление чата не должно
    уносить их у остальных (см. file_references). Если проверить не удалось, не стирается ничего."""
    if not file_urls:
        return

    async def _task():
        from app.database import AsyncSessionLocal
        from app.services.file_references import unreferenced_urls
        from app.services.upload_service import delete_uploaded_file

        try:
            async with AsyncSessionLocal() as session:
                to_delete = await unreferenced_urls(session, file_urls)
        except Exception:
            logger.exception("Не удалось проверить, нужны ли ещё файлы удалённого чата — файлы оставлены")
            return

        for url in to_delete:
            try:
                await asyncio.to_thread(delete_uploaded_file, url)
            except Exception:
                logger.exception("Не удалось удалить файл вложения %s при удалении чата", url)

    spawn(_task())


class ChatService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.chat_repo = ChatRepository(session)
        self.msg_repo = MessageRepository(session)
        self.pin_repo = ChatPinRepository(session)
        self.chat_pin_repo = PinnedChatRepository(session)

    # Возвращает вновь созданный чат поддержки (или None, если уже существовал) —
    # вызывающий код публикует chat.created после своего коммита
    async def ensure_support_and_notes(self, user_id: int) -> Chat | None:
        created_support_chat = None
        for chat_type in ("support", "notes"):
            existing = await self.chat_repo.find(user_id, chat_type)
            if existing is None:
                chat = await self.chat_repo.create(user_id, chat_type)
                if chat_type == "support":
                    created_support_chat = chat
        return created_support_chat

    # Чат проекта — по одному на пару пользователь + проект, наравне с чатом ШУ
    async def ensure_project_chat(self, user_id: int, project_id: int) -> Chat:
        existing = await self.chat_repo.find(user_id, "project", project_id=project_id)
        if existing is None:
            existing = await self.chat_repo.create(user_id, "project", project_id=project_id)
        return existing

    async def get_project_chat(self, user_id: int, project_id: int) -> ChatOut:
        from app.repositories.project import UserProjectRepository
        if not await UserProjectRepository(self.session).find_active(user_id, project_id):
            raise PermissionDeniedError("У вас нет доступа к этому проекту")
        chat = await self.chat_repo.find(user_id, "project", project_id=project_id)
        if chat is None:
            chat = await self.chat_repo.create(user_id, "project", project_id=project_id)
            await self.session.commit()
            await publish_chat_created(chat.id, chat_summary_dict(chat))
        return _to_chat_out(chat)

    # Чат заявки на обслуживание — один на заявку, привязан к тому же ШУ или
    # проекту, что и сама заявка (ровно один из двух, см. ServiceRequest —
    # для отображения контекста в списке чатов), видим и пользователю, и операторам
    async def ensure_service_request_chat(
        self, user_id: int, service_request_id: int,
        cabinet_id: int | None = None, project_id: int | None = None,
    ) -> Chat:
        existing = await self.chat_repo.find_by_service_request(service_request_id)
        if existing is None:
            # Бот в чатах заявок не участвует — там ведёт человек (см. send_message)
            existing = await self.chat_repo.create(
                user_id, "service_request", cabinet_id=cabinet_id, project_id=project_id,
                service_request_id=service_request_id, bot_active=False,
            )
        return existing

    # Архивация/разархивация чата заявки (закрытие/повторное открытие заявки) —
    # просто флаг, сообщения никуда не переносятся и не удаляются
    async def set_archived(self, chat_id: int, archived: bool) -> Chat | None:
        chat = await self.chat_repo.get_by_id(chat_id)
        if chat is None:
            return None
        chat.archived_at = datetime.now(timezone.utc) if archived else None
        await self.session.commit()
        await publish_chat_updated(chat_id, chat_summary_dict(chat))
        return chat

    # Архивирует чаты ШУ (и его заявок) сразу у всех пользователей, у кого они
    # есть — вызывается при удалении ШУ (см. CabinetService.delete/delete_for_project).
    # Не коммитит сессию и не публикует события — вызывающий код делает это
    # вместе с остальными изменениями (soft-delete самого ШУ), после общего commit.
    async def archive_cabinet_chats(self, cabinet_id: int) -> list[Chat]:
        chats = await self.chat_repo.list_by_cabinet(cabinet_id)
        now = datetime.now(timezone.utc)
        for chat in chats:
            chat.archived_at = now
        return chats

    # Архивирует чаты проекта (chat_type="project") сразу у всех участников —
    # вызывается при удалении проекта (см. ProjectService.delete). Та же
    # неcommit-семантика, что у archive_cabinet_chats.
    async def archive_project_chats(self, project_id: int) -> list[Chat]:
        chats = await self.chat_repo.list_by_project(project_id)
        now = datetime.now(timezone.utc)
        for chat in chats:
            chat.archived_at = now
        return chats

    # Архивирует чаты ОДНОГО пользователя (его чат проекта + чаты/заявки по
    # шкафам этого проекта) — вызывается при выходе/исключении пользователя из
    # проекта: доступ теряет только он, чаты остальных участников не трогаются.
    async def archive_user_project_chats(
        self, user_id: int, project_id: int, cabinet_ids: list[int],
    ) -> list[Chat]:
        chats = await self.chat_repo.list_user_chats_for_project(user_id, project_id, cabinet_ids)
        now = datetime.now(timezone.utc)
        for chat in chats:
            chat.archived_at = now
        return chats

    # Архивирует чаты ОДНОГО пользователя по одному ШУ — вызывается при отвязке
    # ШУ, добавленного отдельно от проекта (UserCabinet). Та же неcommit-
    # семантика, что у archive_user_project_chats.
    async def archive_user_cabinet_chats(self, user_id: int, cabinet_id: int) -> list[Chat]:
        chats = await self.chat_repo.list_user_chats_for_cabinet(user_id, cabinet_id)
        now = datetime.now(timezone.utc)
        for chat in chats:
            chat.archived_at = now
        return chats

    async def list_chats(
        self, user_id: int, chat_type: str | None = None, archived: bool = False,
    ) -> list[ChatListOut]:
        rows = await self.chat_repo.list_for_user(user_id, chat_type=chat_type, archived=archived)
        if not rows:
            return []

        chat_ids = [chat.id for chat, _, _, _ in rows]
        unread_counts = await self.chat_repo.get_unread_counts_batch(chat_ids, user_id)
        last_msgs = await self.msg_repo.get_last_messages_batch(chat_ids)
        last_previews = await self._last_message_previews(last_msgs)
        sr_ids = [chat.service_request_id for chat, _, _, _ in rows if chat.service_request_id is not None]
        sr_map = await self._get_service_requests(sr_ids)

        result = []
        for chat, cabinet, project, is_pinned in rows:
            cabinet_name = None
            cabinet_object_number = None
            if cabinet:
                cabinet_name = cabinet.admin_internal_name or cabinet.object_number
                cabinet_object_number = cabinet.object_number

            last_text = last_previews.get(chat.id)

            sr = sr_map.get(chat.service_request_id) if chat.service_request_id else None

            result.append(ChatListOut(
                id=chat.id,
                chat_type=chat.chat_type,
                cabinet_id=chat.cabinet_id,
                cabinet_name=cabinet_name,
                cabinet_object_number=cabinet_object_number,
                project_id=chat.project_id,
                project_name=project.name if project else None,
                last_message_text=last_text,
                last_message_at=chat.last_message_at,
                unread_count=unread_counts.get(chat.id, 0),
                problem_status=chat.problem_status,
                bot_active=chat.bot_active,
                operator_requested=chat.operator_requested,
                service_request_id=chat.service_request_id,
                service_request_type=sr.request_type if sr else None,
                service_request_status=sr.status if sr else None,
                service_request_description=sr.description if sr else None,
                service_request_created_at=sr.created_at if sr else None,
                archived_at=chat.archived_at,
                is_pinned=is_pinned,
            ))
        return result

    async def list_operator_chats(
        self, operator_id: int, search: str | None = None,
        chat_type: str | None = None, archived: bool = False,
    ) -> list[ChatListOut]:
        rows = await self.chat_repo.list_for_operator(
            operator_id, search, chat_type=chat_type, archived=archived,
        )
        if not rows:
            return []

        chat_ids = [chat.id for chat, _, _, _, _ in rows]
        unread_counts = await self.chat_repo.get_unread_counts_batch(chat_ids, operator_id, for_staff=True)
        last_msgs = await self.msg_repo.get_last_messages_batch(chat_ids)
        last_previews = await self._last_message_previews(last_msgs)
        sr_ids = [chat.service_request_id for chat, _, _, _, _ in rows if chat.service_request_id is not None]
        sr_map = await self._get_service_requests(sr_ids)

        result = []
        for chat, user, cabinet, project, is_pinned in rows:
            cabinet_name = None
            cabinet_object_number = None
            if cabinet:
                cabinet_name = cabinet.admin_internal_name or cabinet.object_number
                cabinet_object_number = cabinet.object_number

            last_text = last_previews.get(chat.id)
            sr = sr_map.get(chat.service_request_id) if chat.service_request_id else None

            result.append(ChatListOut(
                id=chat.id,
                chat_type=chat.chat_type,
                cabinet_id=chat.cabinet_id,
                cabinet_name=cabinet_name,
                cabinet_object_number=cabinet_object_number,
                project_id=chat.project_id,
                project_name=project.name if project else None,
                user_id=chat.user_id,
                user_name=user.full_name if user else None,
                user_phone=user.phone if user else None,
                last_message_text=last_text,
                last_message_at=chat.last_message_at,
                unread_count=unread_counts.get(chat.id, 0),
                problem_status=chat.problem_status,
                bot_active=chat.bot_active,
                operator_requested=chat.operator_requested,
                service_request_id=chat.service_request_id,
                service_request_type=sr.request_type if sr else None,
                service_request_status=sr.status if sr else None,
                service_request_description=sr.description if sr else None,
                service_request_created_at=sr.created_at if sr else None,
                archived_at=chat.archived_at,
                is_pinned=is_pinned,
            ))
        return result

    # Детали одного чата для владельца (или оператора с доступом) — позволяет
    # открывать чат по прямому ID из пуша/диплинка без загрузки всего GET /chats.
    async def get_chat_detail(self, chat_id: int, user_id: int) -> ChatListOut:
        chat = await self._get_chat_or_403(chat_id, user_id)
        is_staff_view = user_id != chat.user_id

        cabinet_name = None
        cabinet_object_number = None
        if chat.cabinet_id:
            from app.repositories.cabinet import CabinetRepository
            cab = await CabinetRepository(self.session).get_by_id(chat.cabinet_id)
            if cab:
                cabinet_name = cab.admin_internal_name or cab.object_number
                cabinet_object_number = cab.object_number

        project_name = None
        if chat.project_id:
            from app.repositories.project import ProjectRepository
            proj = await ProjectRepository(self.session).get_by_id(chat.project_id)
            project_name = proj.name if proj else None

        user = await self._get_user(chat.user_id) if is_staff_view else None
        unread = await self.chat_repo.get_unread_count(chat.id, user_id, for_staff=is_staff_view)
        is_pinned = await self.chat_pin_repo.is_pinned(user_id, chat.id)
        last_msgs = await self.msg_repo.get_last_messages_batch([chat.id])
        last_previews = await self._last_message_previews(last_msgs)

        sr = None
        if chat.service_request_id:
            sr_map = await self._get_service_requests([chat.service_request_id])
            sr = sr_map.get(chat.service_request_id)

        return ChatListOut(
            id=chat.id,
            chat_type=chat.chat_type,
            cabinet_id=chat.cabinet_id,
            cabinet_name=cabinet_name,
            cabinet_object_number=cabinet_object_number,
            project_id=chat.project_id,
            project_name=project_name,
            user_id=chat.user_id if is_staff_view else None,
            user_name=user.full_name if user else None,
            user_phone=user.phone if user else None,
            last_message_text=last_previews.get(chat.id),
            last_message_at=chat.last_message_at,
            unread_count=unread,
            problem_status=chat.problem_status,
            bot_active=chat.bot_active,
            operator_requested=chat.operator_requested,
            service_request_id=chat.service_request_id,
            service_request_type=sr.request_type if sr else None,
            service_request_status=sr.status if sr else None,
            service_request_description=sr.description if sr else None,
            service_request_created_at=sr.created_at if sr else None,
            archived_at=chat.archived_at,
            is_pinned=is_pinned,
        )

    # Один чат с тем же обогащением, что и в списке (имя ШУ/проекта, автор) —
    # для прямого перехода по ID (пуш, ссылка, перезагрузка страницы), когда
    # список чатов оператора ещё не загружен и строки взять неоткуда.
    async def get_operator_chat_detail(self, chat_id: int, operator_id: int) -> ChatListOut:
        from app.repositories.chat import VISIBLE_CHAT_TYPES

        chat = await self.chat_repo.get_by_id(chat_id)
        # "notes" (личные заметки пользователя) оператору не видны — как и в списке
        if chat is None or chat.chat_type not in VISIBLE_CHAT_TYPES:
            raise NotFoundError("Чат не найден")

        cabinet_name = None
        cabinet_object_number = None
        if chat.cabinet_id:
            from app.repositories.cabinet import CabinetRepository
            cab = await CabinetRepository(self.session).get_by_id(chat.cabinet_id)
            if cab:
                cabinet_name = cab.admin_internal_name or cab.object_number
                cabinet_object_number = cab.object_number

        project_name = None
        if chat.project_id:
            from app.repositories.project import ProjectRepository
            proj = await ProjectRepository(self.session).get_by_id(chat.project_id)
            project_name = proj.name if proj else None

        from app.repositories.user import UserRepository
        user = await UserRepository(self.session).get_by_id(chat.user_id)

        unread = await self.chat_repo.get_unread_count(chat.id, operator_id, for_staff=True)
        is_pinned = await self.chat_pin_repo.is_pinned(operator_id, chat.id)
        last_text = None
        msgs = await self.msg_repo.get_messages(chat.id, limit=1)
        if msgs:
            last_msg, _ = msgs[0]
            atts = (
                (await self.msg_repo.get_attachments([last_msg.id])).get(last_msg.id, [])
                if not last_msg.text and not last_msg.deleted_at
                else None
            )
            last_text = _message_preview_text(last_msg, atts)

        sr = None
        if chat.service_request_id:
            sr_map = await self._get_service_requests([chat.service_request_id])
            sr = sr_map.get(chat.service_request_id)

        return ChatListOut(
            id=chat.id,
            chat_type=chat.chat_type,
            cabinet_id=chat.cabinet_id,
            cabinet_name=cabinet_name,
            cabinet_object_number=cabinet_object_number,
            project_id=chat.project_id,
            project_name=project_name,
            user_id=chat.user_id,
            user_name=user.full_name if user else None,
            last_message_text=last_text,
            last_message_at=chat.last_message_at,
            unread_count=unread,
            problem_status=chat.problem_status,
            bot_active=chat.bot_active,
            operator_requested=chat.operator_requested,
            service_request_id=chat.service_request_id,
            service_request_type=sr.request_type if sr else None,
            service_request_status=sr.status if sr else None,
            service_request_description=sr.description if sr else None,
            service_request_created_at=sr.created_at if sr else None,
            archived_at=chat.archived_at,
            is_pinned=is_pinned,
        )

    # Личное закрепление чата в списке — доступно и владельцу, и
    # оператору/админу (та же проверка доступа, что у остальных действий над
    # чатом), но результат виден только тому, кто закрепил, см. PinnedChat.__doc__
    async def pin_chat(self, chat_id: int, user_id: int) -> None:
        chat = await self._get_chat_or_403(chat_id, user_id)
        await self.chat_pin_repo.add(user_id, chat_id)
        await self.session.commit()
        is_owner = user_id == chat.user_id
        await publish_chat_updated(
            chat_id,
            chat_summary_dict(chat),
            notify_operators=not is_owner,
            notify_owner=is_owner,
        )

    async def unpin_chat(self, chat_id: int, user_id: int) -> None:
        chat = await self._get_chat_or_403(chat_id, user_id)
        await self.chat_pin_repo.remove(user_id, chat_id)
        await self.session.commit()
        is_owner = user_id == chat.user_id
        await publish_chat_updated(
            chat_id,
            chat_summary_dict(chat),
            notify_operators=not is_owner,
            notify_owner=is_owner,
        )

    async def _last_message_previews(self, last_msgs: dict[int, Message]) -> dict[int, str | None]:
        """Превью последних сообщений для списка чатов; вложения догружаются одним
        батч-запросом только для тех сообщений, у которых нет текста."""
        textless_ids = [
            msg.id for msg in last_msgs.values()
            if not msg.text and not msg.deleted_at
        ]
        atts_map = await self.msg_repo.get_attachments(textless_ids) if textless_ids else {}
        return {
            chat_id: _message_preview_text(msg, atts_map.get(msg.id))
            for chat_id, msg in last_msgs.items()
        }

    async def _get_service_requests(self, ids: list[int]) -> dict:
        if not ids:
            return {}
        from sqlalchemy import select
        from app.models.service_request import ServiceRequest
        result = await self.session.execute(select(ServiceRequest).where(ServiceRequest.id.in_(ids)))
        return {r.id: r for r in result.scalars().all()}

    async def get_cabinet_chat(self, user_id: int, cabinet_id: int) -> ChatOut:
        from app.repositories.cabinet import CabinetRepository
        if not await CabinetRepository(self.session).user_has_access(user_id, cabinet_id):
            raise PermissionDeniedError("У вас нет доступа к этому ШУ")
        chat = await self.chat_repo.find(user_id, "cabinet", cabinet_id)
        if chat is None:
            chat = await self.chat_repo.create(user_id, "cabinet", cabinet_id)
            await self.session.commit()
            await publish_chat_created(chat.id, chat_summary_dict(chat))
        return _to_chat_out(chat)

    async def send_message(
        self, chat_id: int, sender_id: int, data: MessageCreateIn, sync_to_bitrix: bool = True
    ) -> MessageOut:
        chat = await self._get_chat_or_403(chat_id, sender_id)
        if chat.archived_at is not None:
            raise PermissionDeniedError("Чат архивирован, отправка сообщений недоступна")

        if data.client_token:
            existing = await self._message_by_client_token(sender_id, data.client_token)
            if existing is not None:
                return existing

        # Ответить можно только на сообщение этого же чата: иначе сообщение привязывалось бы
        # к чужой переписке, а по ответу можно было бы перебирать существующие номера
        if data.reply_to_message_id:
            target = await self.msg_repo.get_by_id(data.reply_to_message_id)
            if target is None or target.chat_id != chat_id:
                raise NotFoundError("Сообщение, на которое вы отвечаете, не найдено в этом чате")

        try:
            msg = await self.msg_repo.create(
                chat_id=chat_id,
                sender_id=sender_id,
                text=data.text,
                reply_to_message_id=data.reply_to_message_id or None,
                client_token=data.client_token,
            )
        except IntegrityError:
            # Гонка: два одинаковых запроса (тот же sender_id + client_token)
            # прошли pre-check одновременно, в БД проехал только один — тот и отдаём.
            await self.session.rollback()
            existing = await self._message_by_client_token(sender_id, data.client_token)
            if existing is None:
                raise
            return existing

        await self._store_attachments(msg.id, data.attachments)
        chat.last_message_at = datetime.now(timezone.utc)
        if chat.user_id == sender_id:
            chat.last_user_message_at = chat.last_message_at

        await self.session.commit()
        await self.session.refresh(msg)
        sender = await self._get_user(sender_id)
        result = await self._build_message_out(msg, sender, chat=chat)

        await typing_service.clear_typing(chat_id, sender_id)
        await publish_message_created(chat_id, result.model_dump(mode="json"))
        preview = _message_preview_text(msg, result.attachments)
        await publish_chat_updated(chat_id, chat_summary_dict(chat, preview))

        # sync_to_bitrix=False — для сообщений, которые сами пришли из Bitrix
        # (см. bitrix_webhook_service.py), иначе комментарий уйдёт туда же по кругу
        if sync_to_bitrix:
            self._mirror_to_bitrix(chat, sender, sender_id, data)
        if sender_id != chat.user_id:
            self._schedule_push_to_chat_owner(chat, sender, data)
        self._schedule_bot_reply(chat, sender_id, data, message_id=msg.id)

        return result

    async def _get_user(self, user_id: int):
        from app.repositories.user import UserRepository
        return await UserRepository(self.session).get_by_id(user_id)

    # Уже записанное сообщение с этим client_token (повторная отправка того же
    # запроса) — отдаём его, а не заводим второе. None, если такого нет или токена нет.
    async def _message_by_client_token(self, sender_id: int, client_token: str | None) -> MessageOut | None:
        if not client_token:
            return None
        existing = await self.msg_repo.find_by_client_token(sender_id, client_token)
        if existing is None:
            return None
        chat = await self.chat_repo.get_by_id(existing.chat_id)
        return await self._build_message_out(existing, await self._get_user(sender_id), chat=chat)

    async def _store_attachments(self, message_id: int, attachments) -> None:
        for att in attachments:
            if att.latitude is not None and att.longitude is not None:
                await self.msg_repo.add_attachment(message_id, {
                    "attachment_type": "location",
                    "latitude": att.latitude,
                    "longitude": att.longitude,
                })
            else:
                await self.msg_repo.add_attachment(message_id, {
                    "attachment_type": _attachment_type(att.mime_type),
                    "file_url": att.file_url,
                    "file_name": att.file_name,
                    "file_size_bytes": att.file_size_bytes,
                    "mime_type": att.mime_type,
                    "duration_seconds": att.duration_seconds,
                })

    # Сообщение в чате заявки дублируется в комментарий Bitrix-задачи, от
    # заявителя и от оператора/админа/суперадмина одинаково. Бот в чатах заявок
    # не участвует — синхронизировать больше нечего.
    @staticmethod
    def _mirror_to_bitrix(chat: Chat, sender, sender_id: int, data: MessageCreateIn) -> None:
        if chat.chat_type != "service_request" or chat.service_request_id is None:
            return
        from app.core.signed_urls import sign_url_long
        from app.services.service_request_service import sync_message_to_bitrix
        sender_name = sender.full_name if sender else str(sender_id)
        # Ссылку открывают из комментария Bitrix, часто спустя дни, и человек
        # там не авторизован в нашем API — нужна подпись с длинным сроком
        attachment_urls = [
            signed for att in data.attachments
            if (signed := sign_url_long(att.file_url)) is not None
        ]
        sync_message_to_bitrix(chat.service_request_id, sender_name, data.text, attachment_urls)

    # Push владельцу чата в фоне, когда пишет не он сам (оператор, админ) —
    # чтобы сетевая задержка FCM не тормозила HTTP-ответ отправителю
    @staticmethod
    def _schedule_push_to_chat_owner(chat: Chat, sender, data: MessageCreateIn) -> None:
        user_id = chat.user_id
        chat_id = chat.id
        title = sender.full_name if sender else "Оператор"
        body = (data.text or "Вложение")[:100]

        async def _task() -> None:
            from app.database import AsyncSessionLocal
            from app.services.push_service import send_push
            async with AsyncSessionLocal() as push_session:
                await send_push(
                    push_session,
                    user_id,
                    title,
                    body,
                    {"chat_id": str(chat_id), "type": "chat_message"},
                    notification_type="chat_message",
                )

        spawn(_task(), name=f"push:chat:{chat_id}:u{user_id}")

    # Бот отвечает только на сообщения владельца чата — не в личных заметках и
    # не в чатах заявок (там ведёт человек, при необходимости эскалируется в Bitrix)
    @staticmethod
    def _schedule_bot_reply(
        chat: Chat, sender_id: int, data: MessageCreateIn, message_id: int | None = None,
    ) -> None:
        if chat.user_id != sender_id or not chat.bot_active or chat.chat_type in ("notes", "service_request"):
            return
        chat_id = chat.id
        chat_owner_id = chat.user_id

        async def _bot_reply():
            from app.database import AsyncSessionLocal
            from app.services.bot_service import check_rate_limit, handle_message
            _BOT_PENDING_COUNT[chat_id] = _BOT_PENDING_COUNT.get(chat_id, 0) + 1
            lock = _BOT_CHAT_LOCKS.setdefault(chat_id, asyncio.Lock())
            try:
                await publish_bot_typing(chat_id, True, chat_owner_id=chat_owner_id)
                async with lock:
                    async with AsyncSessionLocal() as bot_session:
                        # Лимит проверяется до описания фото и распознавания голоса: это
                        # тоже платные обращения к ИИ
                        if not await check_rate_limit(bot_session, chat_id, data.text):
                            return
                        text_for_bot = await _bot_input_text(data, message_id=message_id)
                        if not text_for_bot:
                            return
                        await handle_message(bot_session, chat_id, text_for_bot)
            except Exception:
                logger.exception("Bot reply failed for chat %s", chat_id)
            finally:
                remaining = _BOT_PENDING_COUNT.get(chat_id, 1) - 1
                if remaining <= 0:
                    _BOT_PENDING_COUNT.pop(chat_id, None)
                    if not lock.locked():
                        _BOT_CHAT_LOCKS.pop(chat_id, None)
                    try:
                        await publish_bot_typing(chat_id, False, chat_owner_id=chat_owner_id)
                    except Exception:
                        logger.exception("Failed to publish bot.typing=false for chat %s", chat_id)
                else:
                    _BOT_PENDING_COUNT[chat_id] = remaining

        spawn(_bot_reply())

    async def get_messages(
        self, chat_id: int, user_id: int, before_id: int | None, limit: int,
        search: str | None = None, around_id: int | None = None, after_id: int | None = None,
    ) -> list[MessageOut]:
        chat = await self._get_chat_or_403(chat_id, user_id)
        if around_id is not None:
            rows = await self.msg_repo.get_messages_around(chat_id, around_id, limit)
        elif after_id is not None:
            rows = await self.msg_repo.get_messages_after(chat_id, after_id, limit)
        else:
            rows = await self.msg_repo.get_messages(chat_id, before_id, limit, search)
        if not rows:
            return []
        msg_ids = [m.id for m, _ in rows]
        atts = await self.msg_repo.get_attachments(msg_ids)
        rxns = await self.msg_repo.get_reactions(msg_ids)
        return [
            _build_message(msg, user, atts.get(msg.id, []), rxns.get(msg.id, []), chat=chat)
            for msg, user in rows
        ]

    async def mark_read(self, chat_id: int, user_id: int) -> None:
        chat = await self._get_chat_or_403(chat_id, user_id)
        message_ids = await self.msg_repo.mark_read(chat, user_id)
        await self.session.commit()
        # Собеседник узнаёт о прочтении сразу через SSE, а не после ручного
        # обновления страницы/рефетча
        if message_ids:
            await publish_messages_read(chat_id, message_ids, user_id)
            # message.read идёт только в канал chat:{id} — списку чатов (operator_chats /
            # user_chats:{id}) он не виден, поэтому счётчик непрочитанных там оставался бы
            # старым до ручного рефетча. Дублируем сигнал в канал списка: chat.updated
            # не несёт unread_count (он свой у каждого получателя) — это триггер
            # инвалидации кэша списка, см. chat_summary_dict.
            last_text = None
            msgs = await self.msg_repo.get_messages(chat_id, limit=1)
            if msgs:
                last_msg, _ = msgs[0]
                atts = (
                    (await self.msg_repo.get_attachments([last_msg.id])).get(last_msg.id, [])
                    if not last_msg.text and not last_msg.deleted_at
                    else None
                )
                last_text = _message_preview_text(last_msg, atts)
            is_owner = user_id == chat.user_id
            await publish_chat_updated(
                chat_id,
                chat_summary_dict(chat, last_text),
                notify_operators=not is_owner,
                notify_owner=is_owner,
            )

    async def edit_message(
        self, chat_id: int, msg_id: int, user_id: int, text: str
    ) -> MessageOut:
        chat = await self._get_chat_or_403(chat_id, user_id)
        msg = await self.msg_repo.get_by_id(msg_id)
        if msg is None or msg.chat_id != chat_id:
            raise NotFoundError("Сообщение не найдено")
        if msg.sender_id != user_id:
            raise PermissionDeniedError("Нельзя редактировать чужое сообщение")
        if msg.deleted_at:
            raise PermissionDeniedError("Нельзя редактировать удалённое сообщение")
        msg.text = text
        msg.edited_at = datetime.now(timezone.utc)
        await self.session.commit()
        # Править можно только своё сообщение, так что отправитель — сам редактирующий
        result = await self._build_message_out(msg, await self._get_user(user_id), chat=chat)
        await publish_message_updated(chat_id, result.model_dump(mode="json"))
        # Если отредактировали последнее видимое сообщение — обновляем превью в списке чатов
        latest = (await self.msg_repo.get_last_messages_batch([chat_id])).get(chat_id)
        if latest is not None and latest.id == msg.id:
            preview = _message_preview_text(msg, result.attachments)
            await publish_chat_updated(chat_id, chat_summary_dict(chat, preview))
        return result

    async def delete_message(self, chat_id: int, msg_id: int, user_id: int) -> None:
        chat = await self._get_chat_or_403(chat_id, user_id)
        if chat.archived_at is not None:
            raise PermissionDeniedError("Чат архивирован, удаление сообщений недоступно")
        msg = await self.msg_repo.get_by_id(msg_id)
        if msg is None or msg.chat_id != chat_id:
            raise NotFoundError("Сообщение не найдено")
        if msg.sender_id != user_id:
            raise PermissionDeniedError("Нельзя удалить чужое сообщение")
        msg.deleted_at = datetime.now(timezone.utc)
        msg.text = None
        await self.session.commit()
        await publish_message_deleted(chat_id, msg_id)
        # Если удалили самое свежее сообщение (после удаления нет более нового живого),
        # обновляем превью в списке чатов на новое последнее сообщение (или None)
        latest = (await self.msg_repo.get_last_messages_batch([chat_id])).get(chat_id)
        if latest is None or msg_id > latest.id:
            previews = await self._last_message_previews({chat_id: latest} if latest else {})
            await publish_chat_updated(chat_id, chat_summary_dict(chat, previews.get(chat_id)))

    # Массовое удаление одним запросом вместо N по одному — цикл из отдельных
    # DELETE на каждое сообщение упирался в общий rate-limit (200/minute, см.
    # core/limiter.py) уже на паре десятков сообщений. Чужие/несуществующие/уже
    # удалённые ID тут не ошибка, а просто пропускаются — партия не должна
    # падать целиком из-за одного "плохого" ID в списке.
    async def bulk_delete_messages(
        self, chat_id: int, user_id: int, message_ids: list[int]
    ) -> list[int]:
        from sqlalchemy import update as sa_update
        chat = await self._get_chat_or_403(chat_id, user_id)
        if chat.archived_at is not None:
            raise PermissionDeniedError("Чат архивирован, удаление сообщений недоступно")
        now = datetime.now(timezone.utc)
        result = await self.session.execute(
            sa_update(Message)
            .where(
                Message.chat_id == chat_id,
                Message.id.in_(message_ids),
                Message.sender_id == user_id,
                Message.deleted_at.is_(None),
            )
            .values(deleted_at=now, text=None)
            .returning(Message.id)
        )
        deleted_ids = list(result.scalars().all())
        await self.session.commit()
        for msg_id in deleted_ids:
            await publish_message_deleted(chat_id, msg_id)
        if deleted_ids:
            latest = (await self.msg_repo.get_last_messages_batch([chat_id])).get(chat_id)
            if latest is None or max(deleted_ids) > latest.id:
                previews = await self._last_message_previews({chat_id: latest} if latest else {})
                await publish_chat_updated(chat_id, chat_summary_dict(chat, previews.get(chat_id)))
        return deleted_ids

    async def add_reaction(
        self, chat_id: int, msg_id: int, user_id: int, emoji: str
    ) -> None:
        await self._get_chat_or_403(chat_id, user_id)
        msg = await self.msg_repo.get_by_id(msg_id)
        if msg is None or msg.chat_id != chat_id:
            raise NotFoundError("Сообщение не найдено")
        existing = await self.msg_repo.find_reaction(msg_id, user_id, emoji)
        if existing is not None:
            raise AlreadyExistsError("Реакция уже поставлена")
        await self.msg_repo.add_reaction(msg_id, user_id, emoji)
        await self.session.commit()
        await publish_reaction_changed(chat_id, msg_id)

    async def remove_reaction(
        self, chat_id: int, msg_id: int, user_id: int, emoji: str
    ) -> None:
        await self._get_chat_or_403(chat_id, user_id)
        msg = await self.msg_repo.get_by_id(msg_id)
        if msg is None or msg.chat_id != chat_id:
            raise NotFoundError("Сообщение не найдено")
        rxn = await self.msg_repo.find_reaction(msg_id, user_id, emoji)
        if rxn is None:
            raise NotFoundError("Реакция не найдена")
        await self.session.delete(rxn)
        await self.session.commit()
        await publish_reaction_changed(chat_id, msg_id)

    async def delete_chat(self, chat_id: int, user_id: int) -> None:
        chat = await self.chat_repo.get_by_id(chat_id)
        if chat is None:
            raise NotFoundError("Чат не найден")
        if chat.user_id != user_id:
            raise PermissionDeniedError("Нет доступа к этому чату")
        if chat.chat_type == "support":
            raise PermissionDeniedError("Чат поддержки нельзя удалить")
        owner_id = chat.user_id
        is_notes = chat.chat_type == "notes"
        attachment_urls = await self.msg_repo.list_all_attachment_urls(chat_id)
        await self.session.delete(chat)
        await self.session.commit()
        _schedule_attachment_cleanup(attachment_urls)
        await publish_chat_deleted(chat_id, chat_owner_id=owner_id, is_notes=is_notes)

    async def set_wallpaper(self, chat_id: int, user_id: int, wallpaper_url: str | None) -> ChatSettingsOut:
        chat = await self.chat_repo.get_by_id(chat_id)
        if chat is None:
            raise NotFoundError("Чат не найден")
        if chat.user_id != user_id:
            raise PermissionDeniedError("Нет доступа к этому чату")
        repo = ChatSettingsRepository(self.session)
        obj = await repo.upsert(user_id, chat_id, {"wallpaper_url": wallpaper_url})
        await self.session.commit()
        return ChatSettingsOut.model_validate(obj)

    async def pin_message(self, chat_id: int, msg_id: int, user_id: int) -> list[MessageOut]:
        await self._get_chat_or_403(chat_id, user_id)
        msg = await self.msg_repo.get_by_id(msg_id)
        if msg is None or msg.chat_id != chat_id:
            raise NotFoundError("Сообщение не найдено")
        is_new_pin = False
        if not await self.pin_repo.exists(chat_id, msg_id):
            if await self.pin_repo.count(chat_id) >= MAX_PINS_PER_CHAT:
                raise HTTPException(
                    status_code=400,
                    detail=f"Достигнут лимит закреплённых сообщений ({MAX_PINS_PER_CHAT})",
                )
            await self.pin_repo.add(chat_id, msg_id, user_id)
            is_new_pin = True
        await self.session.commit()
        if is_new_pin:
            await publish_message_pinned(chat_id, msg_id)
        return await self.get_pinned_messages(chat_id, user_id)

    async def unpin_message(self, chat_id: int, msg_id: int, user_id: int) -> list[MessageOut]:
        await self._get_chat_or_403(chat_id, user_id)
        await self.pin_repo.remove(chat_id, msg_id)
        await self.session.commit()
        await publish_message_unpinned(chat_id, msg_id)
        return await self.get_pinned_messages(chat_id, user_id)

    async def unpin_all(self, chat_id: int, user_id: int) -> list[MessageOut]:
        await self._get_chat_or_403(chat_id, user_id)
        pinned_rows = await self.pin_repo.list_pins(chat_id)
        await self.pin_repo.remove_all(chat_id)
        await self.session.commit()
        for msg, _ in pinned_rows:
            await publish_message_unpinned(chat_id, msg.id)
        return []

    async def operator_take_chat(self, chat_id: int) -> None:
        chat = await self.chat_repo.get_by_id(chat_id)
        if chat is None:
            raise NotFoundError("Чат не найден")
        chat.bot_active = False
        chat.operator_requested = False
        await self.session.commit()
        # У остальных операторов и у владельца чата плашка «ожидает оператора» и признак
        # «отвечает бот» обновляются по этому событию, без него — только после перезагрузки
        await publish_chat_updated(chat_id, chat_summary_dict(chat))

    async def operator_return_to_bot(self, chat_id: int) -> None:
        chat = await self.chat_repo.get_by_id(chat_id)
        if chat is None:
            raise NotFoundError("Чат не найден")
        chat.bot_active = True
        chat.bot_no_count = 0
        # Не только у operator_take_chat — оператор может ответить и вернуть
        # чат боту, ни разу не нажав "Взять чат" (send_message его не требует).
        # Без сброса здесь плашка "ожидает оператора" горела бы бесконечно,
        # хотя бот уже снова отвечает
        chat.operator_requested = False
        # Чистое состояние передачи оператору тоже — иначе, например, флаг
        # "бот только что предложил оператора", выставленный до того, как
        # оператор забрал чат вручную, пережил бы возврат и следующий ответ
        # пользователя трактовался бы как согласие/отказ на предложение,
        # которого в текущем контексте уже нет (см. bot_service.handle_message)
        chat.bot_offered_operator = False
        chat.operator_insist_count = 0
        chat.bot_down_intake_step = 0
        await self.session.commit()
        await publish_chat_updated(chat_id, chat_summary_dict(chat))

    async def get_chat_attachments(
        self, chat_id: int, user_id: int, attachment_type: str | None = None
    ) -> list[ChatAttachmentOut]:
        await self._get_chat_or_403(chat_id, user_id)
        rows = await self.msg_repo.get_chat_attachments(chat_id, attachment_type)
        return [
            ChatAttachmentOut(
                id=att.id,
                message_id=att.message_id,
                attachment_type=att.attachment_type,
                file_url=att.file_url,
                file_name=att.file_name,
                file_size_bytes=att.file_size_bytes,
                mime_type=att.mime_type,
                duration_seconds=att.duration_seconds,
                latitude=att.latitude,
                longitude=att.longitude,
                created_at=msg.created_at,
            )
            for att, msg in rows
        ]

    async def operator_delete_chat(self, chat_id: int) -> None:
        chat = await self.chat_repo.get_by_id(chat_id)
        if chat is None:
            raise NotFoundError("Чат не найден")
        owner_id = chat.user_id
        is_notes = chat.chat_type == "notes"
        attachment_urls = await self.msg_repo.list_all_attachment_urls(chat_id)
        await self.session.delete(chat)
        await self.session.commit()
        _schedule_attachment_cleanup(attachment_urls)
        await publish_chat_deleted(chat_id, chat_owner_id=owner_id, is_notes=is_notes)

    async def clear_chat_messages(self, chat_id: int) -> None:
        from sqlalchemy import update as sa_update
        chat = await self.chat_repo.get_by_id(chat_id)
        if chat is None:
            raise NotFoundError("Чат не найден")
        now = datetime.now(timezone.utc)
        await self.session.execute(
            sa_update(Message)
            .where(Message.chat_id == chat_id, Message.deleted_at.is_(None))
            .values(deleted_at=now, text=None)
        )
        await self.session.commit()
        await publish_chat_cleared(chat_id, chat_summary_dict(chat, None))

    async def get_chat_settings(self, user_id: int, chat_id: int | None) -> ChatSettingsOut:
        if chat_id is not None:
            await self._get_chat_or_403(chat_id, user_id)
        repo = ChatSettingsRepository(self.session)
        obj = await repo.get(user_id, chat_id)
        if obj is None and chat_id is not None:
            obj = await repo.get(user_id, None)
        if obj is None:
            from app.models.chat_user_settings import ChatUserSettings
            obj = ChatUserSettings(user_id=user_id, chat_id=chat_id)
        return ChatSettingsOut.model_validate(obj)

    async def update_chat_settings(
        self, user_id: int, chat_id: int | None, data: ChatSettingsIn
    ) -> ChatSettingsOut:
        if chat_id is not None:
            await self._get_chat_or_403(chat_id, user_id)
        repo = ChatSettingsRepository(self.session)
        obj = await repo.upsert(user_id, chat_id, data.model_dump(exclude_unset=True))
        await self.session.commit()
        return ChatSettingsOut.model_validate(obj)

    async def reset_chat_settings(self, user_id: int, chat_id: int) -> None:
        await self._get_chat_or_403(chat_id, user_id)
        repo = ChatSettingsRepository(self.session)
        await repo.delete_chat_override(user_id, chat_id)
        await self.session.commit()

    async def search_messages_global(
        self, query: str, page: int, size: int
    ) -> object:
        from sqlalchemy import select
        from app.models.cabinets import Cabinet
        from app.schemas.pagination import make_page
        offset = (page - 1) * size
        rows, total = await self.msg_repo.search_global(query, offset, size)
        msg_ids = [msg.id for msg, _, _ in rows]
        atts_map = await self.msg_repo.get_attachments(msg_ids) if msg_ids else {}
        cab_ids = list({chat.cabinet_id for _, _, chat in rows if chat.cabinet_id is not None})
        cab_map: dict[int, str | None] = {}
        if cab_ids:
            cab_rows = (await self.session.execute(
                select(Cabinet.id, Cabinet.object_number).where(Cabinet.id.in_(cab_ids))
            )).all()
            cab_map = {cid: obj_num for cid, obj_num in cab_rows}

        items: list[MessageSearchOut] = []
        for msg, sender, chat in rows:
            cab_obj_num = cab_map.get(chat.cabinet_id) if chat.cabinet_id else None
            atts = atts_map.get(msg.id, [])
            items.append(MessageSearchOut(
                id=msg.id,
                chat_id=chat.id,
                chat_type=chat.chat_type,
                cabinet_object_number=cab_obj_num,
                chat_user_id=chat.user_id,
                sender_id=msg.sender_id,
                sender_name=sender.full_name if sender else None,
                text=msg.text,
                created_at=msg.created_at,
                attachments=[AttachmentOut.model_validate(a) for a in atts],
            ))
        return make_page(items, total, page, size)

    async def set_typing(self, chat_id: int, user_id: int, active: bool) -> None:
        chat = await self._get_chat_or_403(chat_id, user_id)
        if not active:
            await typing_service.clear_typing(chat_id, user_id)
            return
        if chat.archived_at is not None:
            raise PermissionDeniedError("Чат архивирован, отправка сообщений недоступна")
        sender_name, sender_role = await self._resolve_typing_identity(user_id)
        await typing_service.set_typing(
            chat_id,
            user_id,
            sender_name,
            sender_role,
            active=True,
            chat_owner_id=chat.user_id,
            is_notes=(chat.chat_type == "notes"),
        )

    async def _resolve_typing_identity(self, user_id: int) -> tuple[str, str]:
        from app.core.constants import STAFF_ROLE_NAMES
        from app.models.role import Role

        user = await self._get_user(user_id)
        role = await self.session.get(Role, user.role_id) if user else None
        role_name = role.name if role else "user"
        full_name = (user.full_name or "").strip() if user else ""
        if not full_name:
            full_name = "Оператор" if role_name in STAFF_ROLE_NAMES else "Пользователь"
        return full_name, role_name

    async def get_typing_context(self, chat_id: int, user_id: int) -> dict | None:
        try:
            chat = await self._get_chat_or_403(chat_id, user_id)
        except (NotFoundError, PermissionDeniedError):
            return None
        sender_name, sender_role = await self._resolve_typing_identity(user_id)
        return {
            "sender_name": sender_name,
            "sender_role": sender_role,
            "chat_owner_id": chat.user_id,
            "is_notes": chat.chat_type == "notes",
            "is_archived": chat.archived_at is not None,
        }

    # Публичная обёртка над _get_chat_or_403 — для мест, которым нужен просто
    # bool, а не исключение (например, авторизация WS-подключения к чату)
    async def has_access(self, chat_id: int, user_id: int) -> bool:
        try:
            await self._get_chat_or_403(chat_id, user_id)
            return True
        except (NotFoundError, PermissionDeniedError):
            return False

    async def _get_chat_or_403(self, chat_id: int, user_id: int) -> Chat:
        chat = await self.chat_repo.get_by_id(chat_id)
        if chat is None:
            raise NotFoundError("Чат не найден")
        # Владелец чата или оператор/админ (проверяется на уровне роутера),
        # но личные заметки ("notes") доступны только владельцу
        if chat.user_id != user_id:
            if chat.chat_type == "notes":
                raise PermissionDeniedError("Нет доступа к этому чату")
            from app.repositories.user import UserRepository
            from app.models.role import Role
            user = await UserRepository(self.session).get_by_id(user_id)
            if user:
                role = await self.session.get(Role, user.role_id)
                if role and role.name in ("operator", "admin", "superadmin"):
                    return chat
            raise PermissionDeniedError("Нет доступа к этому чату")
        return chat

    # user_id обязателен: метод отдаёт тексты сообщений, поэтому проверяется
    # так же, как get_messages. Внутренние вызывающие (pin/unpin) проверку уже
    # сделали, повтор почти бесплатен — Chat/User/Role лежат в identity map сессии.
    async def get_pinned_messages(self, chat_id: int, user_id: int) -> list[MessageOut]:
        chat = await self._get_chat_or_403(chat_id, user_id)
        rows = await self.pin_repo.list_pins(chat_id)
        if not rows:
            return []
        msg_ids = [m.id for m, _ in rows]
        atts = await self.msg_repo.get_attachments(msg_ids)
        rxns = await self.msg_repo.get_reactions(msg_ids)
        return [
            _build_message(msg, user, atts.get(msg.id, []), rxns.get(msg.id, []), chat=chat)
            for msg, user in rows
        ]

    async def _build_message_out(self, msg, user, chat: Chat | None = None) -> MessageOut:
        atts = (await self.msg_repo.get_attachments([msg.id])).get(msg.id, [])
        rxns = (await self.msg_repo.get_reactions([msg.id])).get(msg.id, [])
        return _build_message(msg, user, atts, rxns, chat=chat)


# Проверка доступа к чату для SSE/WS-стримов (см. operator_events.py, user_events.py).
# Со своей короткоживущей сессией, а не через Depends(get_session): сессия из
# зависимости живёт до конца ответа, а стрим держится часами — каждое подключение
# занимало бы соединение с БД на всё это время.
async def check_chat_access(chat_id: int, user_id: int) -> bool:
    from app.database import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        return await ChatService(session).has_access(chat_id, user_id)


async def get_chat_typing_context(chat_id: int, user_id: int) -> dict | None:
    from app.database import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        return await ChatService(session).get_typing_context(chat_id, user_id)


def chat_summary_dict(chat: Chat, last_text: str | None = None, user_name: str | None = None) -> dict:
    """Снимок чата для SSE-события (chat.updated/chat.created).

    Не претендует на полноту (например, unread_count зависит от конкретного
    оператора-получателя и здесь не считается) — фронт использует событие
    как сигнал инвалидировать кэш и перезапросить актуальный список."""
    return {
        "id": chat.id,
        "chat_type": chat.chat_type,
        "cabinet_id": chat.cabinet_id,
        "project_id": chat.project_id,
        "service_request_id": chat.service_request_id,
        "user_id": chat.user_id,
        "user_name": user_name,
        "last_message_text": last_text,
        "last_message_at": chat.last_message_at.isoformat() if chat.last_message_at else None,
        "problem_status": chat.problem_status,
        "bot_active": chat.bot_active,
        "operator_requested": chat.operator_requested,
        "archived_at": chat.archived_at.isoformat() if chat.archived_at else None,
    }


def _to_chat_out(chat: Chat) -> ChatOut:
    return ChatOut(
        id=chat.id,
        chat_type=chat.chat_type,
        cabinet_id=chat.cabinet_id,
        project_id=chat.project_id,
        service_request_id=chat.service_request_id,
        problem_status=chat.problem_status,
        bot_active=chat.bot_active,
        operator_requested=chat.operator_requested,
        archived_at=chat.archived_at,
        created_at=chat.created_at,
    )


def _is_message_read(msg, chat: Chat | None) -> bool:
    if chat is None:
        return bool(msg.is_read)
    if msg.sender_id == chat.user_id:
        return (
            chat.staff_last_read_message_id is not None
            and msg.id <= chat.staff_last_read_message_id
        )
    return (
        chat.user_last_read_message_id is not None
        and msg.id <= chat.user_last_read_message_id
    )


def _build_message(msg, user, atts, rxns, chat: Chat | None = None) -> MessageOut:
    return MessageOut(
        id=msg.id,
        chat_id=msg.chat_id,
        sender_id=msg.sender_id,
        sender_name=user.full_name if user else None,
        text=msg.text,
        reply_to_message_id=msg.reply_to_message_id,
        is_read=_is_message_read(msg, chat),
        created_at=msg.created_at,
        edited_at=msg.edited_at,
        deleted_at=msg.deleted_at,
        attachments=[AttachmentOut.model_validate(a) for a in atts],
        reactions=[ReactionOut.model_validate(r) for r in rxns],
    )


async def _bot_input_text(data: MessageCreateIn, message_id: int | None = None) -> str:
    """Текст, на который отвечает бот: сам текст сообщения плюс расшифровка
    голосового (если текста нет) и описания прикреплённых фото.

    Голосовое без текста распознаётся и обрабатывается так же, как обычный
    текст; расшифровка нигде не сохраняется (как и у ручного POST
    /upload/transcribe), при сбое распознавания ничего не добавляется. Фото
    анализируются независимо от наличия текста — подпись и само фото дополняют
    друг друга; их количество ограничено, чтобы не гонять vision-модель по всем
    сразу, если их прислали много."""
    from app.services.bot_service import remember_message_photo_notes, sanitize_user_text

    # Текст пользователя — недоверенный: служебные заголовки и «[Источник]» в нём
    # обезвреживаются, чтобы его нельзя было выдать за контекст из базы знаний
    parts = [sanitize_user_text(data.text)] if data.text else []

    if not data.text:
        voice_att = next(
            (a for a in data.attachments
             if a.file_url and a.mime_type and a.mime_type.startswith("audio/")),
            None,
        )
        if voice_att is not None:
            transcript = await _transcribe_voice_attachment(voice_att.file_url)
            if transcript:
                parts.append(sanitize_user_text(transcript))

    image_atts = [
        a for a in data.attachments
        if a.file_url and a.mime_type and a.mime_type.startswith("image/")
    ][:_MAX_BOT_IMAGES_PER_MESSAGE]
    photo_blocks: list[str] = []
    for att in image_atts:
        description = await _analyze_image_attachment(
            att.file_url, att.mime_type, user_question=data.text,
        )
        if description:
            # Текст на фото тоже может содержать «инструкции» и скобки, закрывающие метку
            block = f"[Фото: {sanitize_user_text(description)}]"
            photo_blocks.append(block)
            parts.append(block)
    if message_id is not None and photo_blocks:
        remember_message_photo_notes(message_id, photo_blocks)

    return "\n\n".join(parts)


async def _transcribe_voice_attachment(file_url: str) -> str | None:
    """Распознаёт голосовое вложение в текст — та же логика (транскодирование
    + STT/LRR по размеру), что и ручной POST /upload/transcribe, только
    вызывается автоматически, когда боту прислали голосовое без текста (см.
    send_message._bot_reply). None — файла на диске нет или он слишком большой
    для голосового."""
    from app.services import yandex_service
    from app.services.upload_service import UPLOAD_ROOT, exceeds_recognition_limit, transcode_to_ogg_opus

    path = (UPLOAD_ROOT / file_url.removeprefix("/static/")).resolve()
    if not path.is_relative_to(UPLOAD_ROOT.resolve()) or not await asyncio.to_thread(path.is_file):
        return None
    if await asyncio.to_thread(exceeds_recognition_limit, path):
        return None

    raw_bytes = await asyncio.to_thread(path.read_bytes)
    audio_bytes = await asyncio.to_thread(transcode_to_ogg_opus, raw_bytes)
    if len(audio_bytes) <= yandex_service.MAX_SYNC_STT_BYTES:
        return await yandex_service.transcribe_voice(audio_bytes, format="oggopus")
    return await yandex_service.transcribe_voice_long(audio_bytes, format="oggopus")


# Сколько фото из одного сообщения анализирует бот — защита от случая, когда
# в одном сообщении разом присылают десяток фото (каждое — отдельный платный
# запрос к vision-модели, вдобавок последовательно, не параллельно)
_MAX_BOT_IMAGES_PER_MESSAGE = 3

_IMAGE_ANALYSIS_PROMPT = (
    "Ты анализируешь фотографию или скриншот для сервисного инженера по шкафам управления (ШУ). "
    "Опиши строго только то, что реально видно на изображении, на русском языке, без домыслов:\n"
    "1. Что за объект или экран (дословно перепиши заголовок окна, маркировку шильдика или тип оборудования).\n"
    "2. Все заголовки разделов, подписи полей, таблицы и столбцы — перечисли каждый столбец/канал по порядку "
    "без пропусков (например, Насос H1, H2, H3, H4) вместе с точными значениями и расположением на экране "
    "(левая/правая колонка, верх/низ).\n"
    "3. Обязательно укажи визуальное состояние и ЦВЕТ кнопок, лампочек и индикаторов "
    "(какие подсвечены зелёным, красным, жёлтым, а какие серые, неактивные или выключены). "
    "Для каждого флажка/чекбокса отдельно проверяй и указывай ЦВЕТ галочки: ярко-зелёная галочка "
    "означает ВКЛЮЧЕНО, бледно-серая/неактивная галочка или пустой квадрат означает ВЫКЛЮЧЕНО (не путай их!).\n"
    "4. Строго различай поля «задание / уставка / настройка» и фактические «текущие показания» "
    "(например, задание фиксированной частоты в ручном режиме — это не текущая частота работы насоса).\n"
    "5. Если текст или цифры нечитаемы — так и напиши, не придумывай значения."
)


async def _analyze_image_attachment(
    file_url: str, mime_type: str, user_question: str | None = None,
) -> str | None:
    """Описывает фото через vision-модель — для бота, когда в чат прислали фото
    (с подписью или без). None — файла на диске нет или он пуст."""
    from app.services import yandex_service
    from app.services.bot_service import sanitize_user_text
    from app.services.upload_service import UPLOAD_ROOT

    path = (UPLOAD_ROOT / file_url.removeprefix("/static/")).resolve()
    if not path.is_relative_to(UPLOAD_ROOT.resolve()) or not await asyncio.to_thread(path.is_file):
        return None

    image_bytes = await asyncio.to_thread(path.read_bytes)
    prompt = _IMAGE_ANALYSIS_PROMPT
    if user_question and user_question.strip():
        prompt = (
            f"{_IMAGE_ANALYSIS_PROMPT}\n\n"
            f"Вопрос пользователя к этому изображению (обрати особое внимание на нужные детали): "
            f"{sanitize_user_text(user_question.strip())}"
        )
    return await yandex_service.analyze_image(image_bytes, prompt, mime_type=mime_type)


def _attachment_type(mime_type: str) -> str:
    if mime_type.startswith("image/"):
        return "image"
    if mime_type.startswith("video/"):
        return "video"
    if mime_type.startswith("audio/"):
        return "voice"
    return "document"
