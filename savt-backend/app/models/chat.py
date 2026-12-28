from datetime import datetime
from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Integer, String, func, text
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy import Index

from app.database import Base


class Chat(Base):
    __tablename__ = "chats"

    id: Mapped[int] = mapped_column(primary_key=True)
    # ид пользователя
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    # cabinet | support | notes | service_request | project
    chat_type: Mapped[str] = mapped_column(String(20), index=True)
    # ид шкафа
    cabinet_id: Mapped[int | None] = mapped_column(ForeignKey("cabinets.id"), index=True)
    # ид проекта (только для chat_type='project') — проект самостоятельная
    # сущность со своим чатом, наравне с ШУ
    project_id: Mapped[int | None] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    # ид заявки на обслуживание (только для chat_type='service_request')
    service_request_id: Mapped[int | None] = mapped_column(
        ForeignKey("service_requests.id", ondelete="CASCADE"), index=True
    )
    # время последнего сообщения
    last_message_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), index=True
    )
    # время создания
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    # True = бот отвечает, False = оператор ведёт чат
    bot_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    # пользователь запросил оператора, ждёт подключения
    operator_requested: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # счётчик подряд идущих "нет" на вопрос "решилась проблема?"
    bot_no_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # open | resolved
    problem_status: Mapped[str] = mapped_column(
        String(20), default="open", server_default="open", index=True
    )
    # отправлял ли бот follow-up после долгого молчания
    follow_up_sent: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # бот только что сам предложил позвать оператора (дописал готовую фразу
    # после исчерпания попыток) — следующий ответ пользователя трактуется как
    # согласие/отказ безусловно, а не по счётчику bot_no_count. Сбрасывается
    # сразу после обработки ответа. См. handle_message
    bot_offered_operator: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # счётчик НЕЗАПРОШЕННЫХ (бот не предлагал) прямых просьб оператора подряд —
    # пока < 2, бот настаивает на своей помощи вместо немедленной передачи.
    # Сбрасывается, как только пользователь получает реальный ответ. См. handle_message
    operator_insist_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # 0 = не идёт; 1..len(_BOT_DOWN_QUESTIONS) = ждём ответ на вопрос с этим
    # номером после сбоя Yandex API — бот задаёт уточняющие вопросы по одному,
    # а не все разом, чтобы проследить, что пользователь ответил на каждый,
    # прежде чем передать оператору. См. handle_message
    bot_down_intake_step: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # время последнего сообщения от пользователя (для follow-up таймера)
    last_user_message_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Раздельные курсоры прочтения по сторонам диалога: владелец чата читает
    # сообщения поддержки/бота (sender_id != chat.user_id), а сотрудники поддержки —
    # сообщения владельца (sender_id == chat.user_id). Так заход второго оператора
    # не обнуляет непрочитанные клиента, а ответы коллег/бота не висят у операторов.
    user_last_read_message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    staff_last_read_message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # если не NULL - чат в архиве (заявка закрыта): скрыт из активного списка,
    # read-only для новых сообщений; при повторном открытии заявки сбрасывается в NULL.
    # Чисто флаг состояния - сообщения физически никуда не переносятся.
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)

    def __repr__(self) -> str:
        return f"<Chat id={self.id} user_id={self.user_id} type={self.chat_type}>"

    __table_args__ = (
        # один cabinet-чат на пару пользователь + шкаф
        Index(
            "uq_user_cabinet_chat",
            "user_id", "cabinet_id",
            unique=True,
            postgresql_where=text("chat_type = 'cabinet' AND cabinet_id IS NOT NULL"),
        ),
        # один support-чат на пользователя
        Index(
            "uq_user_support_chat",
            "user_id",
            unique=True,
            postgresql_where=text("chat_type = 'support'"),
        ),
        # один notes-чат на пользователя
        Index(
            "uq_user_notes_chat",
            "user_id",
            unique=True,
            postgresql_where=text("chat_type = 'notes'"),
        ),
        # один project-чат на пару пользователь + проект
        Index(
            "uq_user_project_chat",
            "user_id", "project_id",
            unique=True,
            postgresql_where=text("chat_type = 'project' AND project_id IS NOT NULL"),
        ),
        # один чат на заявку
        Index(
            "uq_chat_service_request",
            "service_request_id",
            unique=True,
            postgresql_where=text("service_request_id IS NOT NULL"),
        ),
        CheckConstraint(
            "problem_status IN ('open', 'resolved')",
            name="ck_chat_problem_status",
        ),
        CheckConstraint(
            "chat_type IN ('cabinet', 'support', 'notes', 'service_request', 'project')",
            name="ck_chat_type",
        ),
    )
