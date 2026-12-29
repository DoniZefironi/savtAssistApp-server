from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AlreadyExistsError, NotFoundError
from app.models.password_reset_request import PasswordResetRequest
from app.repositories.password_reset_request import PasswordResetRequestRepository
from app.repositories.user import UserRepository
from app.schemas.auth import (
    AdminPasswordResetRequestOut,
    PasswordResetRequestCreateIn,
    PasswordResetRequestOut,
)
from app.schemas.pagination import PageOut, make_page
from app.schemas.requests import RejectRequestIn
from app.services.audit_service import AuditLogger
from app.services.realtime_events import publish_requests_changed
from app.services.request_resolution import ensure_pending, next_fake_request_id, resolve_request


class PasswordResetRequestService:
    """Сброс пароля через заявку с одобрением администратора — для тех, у кого
    нет привязанного Telegram и кто поэтому не может пройти обычный
    AuthService.password_reset_* (там channel только "telegram"). Та же логика
    доверия, что у PhoneChangeService: систему не спрашивают, владеет ли
    заявитель аккаунтом — это вне приложения проверяет администратор.

    Заявитель будущий пароль не выбирает: подать заявку на чужой номер может кто угодно,
    и одобрение по правдоподобному комментарию отдавало бы ему аккаунт. При одобрении
    сервер выдаёт временный пароль, администратор сообщает его владельцу по проверенному
    каналу, а при первом входе пароль приходится сменить."""

    def __init__(self, session: AsyncSession):
        self.session = session
        self.repo = PasswordResetRequestRepository(session)
        self.user_repo = UserRepository(session)
        self.audit = AuditLogger(session)

    # --- Заявитель (без авторизации — он не может войти, в этом и проблема) ---

    async def submit(self, data: PasswordResetRequestCreateIn) -> PasswordResetRequestOut:
        # Эндпоинт открыт без авторизации, поэтому ответ один и тот же для любого номера:
        # иначе по нему можно перебирать телефоны зарегистрированных людей. Заявка, если
        # пользователя нет или заявка уже ждёт решения, просто не заводится
        user = await self.user_repo.find_by_phone(data.phone)
        if (
            user is None
            or not user.is_active
            or await self.repo.find_pending_for_user(user.id) is not None
        ):
            return PasswordResetRequestOut(
                id=await next_fake_request_id(self.session, PasswordResetRequest),
                status="pending",
                created_at=datetime.now(timezone.utc),
            )

        req = await self.repo.create(user_id=user.id, user_comment=data.user_comment)
        self.audit.log(
            "password_reset_request.create", "password_reset_request", req.id, user.id, "user", {},
        )
        await self.session.commit()
        await publish_requests_changed("password_reset", req.id)
        return PasswordResetRequestOut(id=req.id, status=req.status, created_at=req.created_at)

    # --- Администратор ---

    async def list_requests(
        self, status: str | None = None, search: str | None = None,
        sort_by: str = "created_at", sort_order: str = "desc",
        page: int = 1, size: int = 20,
    ) -> PageOut[AdminPasswordResetRequestOut]:
        rows, total = await self.repo.list_admin(
            status=status, search=search, sort_by=sort_by, sort_order=sort_order,
            offset=(page - 1) * size, limit=size,
        )
        admin_names = await self.user_repo.get_names_by_ids(
            [req.resolved_by_admin_id for req, _ in rows if req.resolved_by_admin_id]
        )
        items = [
            AdminPasswordResetRequestOut(
                id=req.id,
                user_id=req.user_id,
                user_full_name=user.full_name,
                user_phone=user.phone,
                user_type=user.user_type,
                organization_name=user.organization_name,
                user_is_verified=user.is_verified,
                user_registered_at=user.created_at,
                user_comment=req.user_comment,
                status=req.status,
                admin_response=req.admin_response,
                resolved_by_admin_id=req.resolved_by_admin_id,
                resolved_by_admin_name=admin_names.get(req.resolved_by_admin_id),
                created_at=req.created_at,
                resolved_at=req.resolved_at,
            )
            for req, user in rows
        ]
        return make_page(items, total, page, size)

    # Одобрение выдаёт временный пароль и отзывает все текущие сессии. Пароль
    # возвращается администратору один раз (в базе только хеш) и требует смены
    # при первом входе
    async def approve(
        self, request_id: int, admin_response: str | None, admin_id: int, actor_role: str
    ) -> str:
        req = await self.repo.get_by_id(request_id)
        if req is None:
            raise NotFoundError("Заявка не найдена")
        ensure_pending(req)

        user = await self.user_repo.get_by_id(req.user_id)
        if user is None:
            raise NotFoundError("Пользователь не найден")

        from app.core.security import generate_temporary_password, hash_password_async

        temporary_password = generate_temporary_password()
        user.hashed_password = await hash_password_async(temporary_password)
        user.must_change_password = True

        from app.repositories.auth import RefreshTokenRepository
        await RefreshTokenRepository(self.session).revoke_all_for_user(user.id)

        resolve_request(req, "approved", admin_response, admin_id)

        self.audit.log(
            "password_reset_request.approve", "password_reset_request", request_id,
            admin_id, actor_role, {"user_id": req.user_id},
        )
        await self.session.commit()
        await publish_requests_changed("password_reset", request_id)

        from app.services.notification_service import NotificationService
        await NotificationService(self.session).send(
            user_id=req.user_id,
            type_="request_status",
            title="Пароль сброшен",
            body="Администратор сбросил пароль. Временный пароль он сообщит вам лично, "
                 "после входа его нужно сменить",
            data={"type": "password_reset", "request_id": str(request_id)},
        )
        return temporary_password

    async def reject(
        self, request_id: int, data: RejectRequestIn, admin_id: int, actor_role: str
    ) -> None:
        req = await self.repo.get_by_id(request_id)
        if req is None:
            raise NotFoundError("Заявка не найдена")
        ensure_pending(req)

        resolve_request(req, "rejected", data.admin_response, admin_id)

        self.audit.log(
            "password_reset_request.reject", "password_reset_request", request_id,
            admin_id, actor_role, {"user_id": req.user_id, "reason": data.admin_response},
        )
        await self.session.commit()
        await publish_requests_changed("password_reset", request_id)

        from app.services.notification_service import NotificationService
        await NotificationService(self.session).send(
            user_id=req.user_id,
            type_="request_status",
            title="Заявка на сброс пароля отклонена",
            body=data.admin_response,
            data={"type": "password_reset", "request_id": str(request_id)},
        )
