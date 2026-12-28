from typing import Literal

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import RoleName
from app.core.dependencies import get_role_from_token, get_session, require_role
from app.models.user import User
from app.schemas.admin_users import (
    AdminUserDetailOut,
    AdminUserListOut,
    BanUserIn,
    CabinetUserOut,
    CreateAdminIn,
    CreateOperatorIn,
    CreateUserIn,
    RemoveUserFromCabinetIn,
)
from app.schemas.pagination import PageOut
from app.services.admin_user_service import AdminUserService

router = APIRouter(tags=["admin: users"])

# Создать администратора (только суперадмин)
@router.post("/admin/users/admins", response_model=AdminUserListOut, status_code=status.HTTP_201_CREATED)
async def create_admin(
    payload: CreateAdminIn,
    actor: User = Depends(require_role(RoleName.SUPERADMIN)),
    actor_role: str = Depends(get_role_from_token),
    session: AsyncSession = Depends(get_session),
):
    return await AdminUserService(session).create_admin(payload, actor.id, actor_role)


# Создать оператора
@router.post("/admin/users/operators", response_model=AdminUserListOut, status_code=status.HTTP_201_CREATED)
async def create_operator(
    payload: CreateOperatorIn,
    actor: User = Depends(require_role(RoleName.ADMIN)),
    actor_role: str = Depends(get_role_from_token),
    session: AsyncSession = Depends(get_session),
):
    return await AdminUserService(session).create_operator(payload, actor.id, actor_role)


# Создать пользователя (role=user) напрямую, минуя Telegram-подтверждение —
# для случаев, когда админ регистрирует человека сам (например, по телефону)
@router.post("/admin/users", response_model=AdminUserListOut, status_code=status.HTTP_201_CREATED)
async def create_user(
    payload: CreateUserIn,
    actor: User = Depends(require_role(RoleName.ADMIN)),
    actor_role: str = Depends(get_role_from_token),
    session: AsyncSession = Depends(get_session),
):
    return await AdminUserService(session).create_user(payload, actor.id, actor_role)


# Пользователи (role=user)
@router.get("/admin/users", response_model=PageOut[AdminUserListOut])
async def list_users(
    search: str | None = Query(None),
    is_active: bool | None = Query(None),
    is_verified: bool | None = Query(None),
    is_phone_verified: bool | None = Query(None),
    user_type: str | None = Query(None, pattern="^(individual|organization)$"),
    sort_by: str = Query("created_at", pattern="^(created_at|full_name|phone|email|login|organization_name|role)$"),
    sort_order: str = Query("desc", pattern="^(asc|desc)$"),
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    _: User = Depends(require_role(RoleName.ADMIN, RoleName.OPERATOR)),
    session: AsyncSession = Depends(get_session),
):
    return await AdminUserService(session).list_users(
        query=search, is_active=is_active,
        is_verified=is_verified, is_phone_verified=is_phone_verified,
        user_type=user_type, role="user", sort_by=sort_by, sort_order=sort_order,
        page=page, size=size,
    )


# Создать оператора (короткий путь)
@router.post("/admin/operators", response_model=AdminUserListOut, status_code=status.HTTP_201_CREATED)
async def create_operator_short(
    payload: CreateOperatorIn,
    actor: User = Depends(require_role(RoleName.ADMIN)),
    actor_role: str = Depends(get_role_from_token),
    session: AsyncSession = Depends(get_session),
):
    return await AdminUserService(session).create_operator(payload, actor.id, actor_role)


# Удалить оператора (короткий путь)
@router.delete("/admin/operators/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_operator_short(
    user_id: int,
    actor: User = Depends(require_role(RoleName.ADMIN)),
    actor_role: str = Depends(get_role_from_token),
    session: AsyncSession = Depends(get_session),
):
    await AdminUserService(session).delete_operator(user_id, actor.id, actor_role)


# Операторы (role=operator)
@router.get("/admin/operators", response_model=PageOut[AdminUserListOut])
async def list_operators(
    search: str | None = Query(None),
    is_active: bool | None = Query(None),
    is_verified: bool | None = Query(None),
    is_phone_verified: bool | None = Query(None),
    user_type: str | None = Query(None, pattern="^(individual|organization)$"),
    sort_by: str = Query("created_at", pattern="^(created_at|full_name|phone|email|login|organization_name)$"),
    sort_order: str = Query("desc", pattern="^(asc|desc)$"),
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    _: User = Depends(require_role(RoleName.ADMIN, RoleName.OPERATOR)),
    session: AsyncSession = Depends(get_session),
):
    return await AdminUserService(session).list_users(
        query=search, is_active=is_active,
        is_verified=is_verified, is_phone_verified=is_phone_verified,
        user_type=user_type, role="operator", sort_by=sort_by, sort_order=sort_order,
        page=page, size=size,
    )


# Администраторы (role=admin) — только суперадмин
@router.get("/admin/admins", response_model=PageOut[AdminUserListOut])
async def list_admins(
    search: str | None = Query(None),
    is_active: bool | None = Query(None),
    is_verified: bool | None = Query(None),
    is_phone_verified: bool | None = Query(None),
    user_type: str | None = Query(None, pattern="^(individual|organization)$"),
    sort_by: str = Query("created_at", pattern="^(created_at|full_name|phone|email|login|organization_name)$"),
    sort_order: str = Query("desc", pattern="^(asc|desc)$"),
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    _: User = Depends(require_role(RoleName.SUPERADMIN)),
    session: AsyncSession = Depends(get_session),
):
    return await AdminUserService(session).list_users(
        query=search, is_active=is_active,
        is_verified=is_verified, is_phone_verified=is_phone_verified,
        user_type=user_type, role="admin", sort_by=sort_by, sort_order=sort_order,
        page=page, size=size,
    )

# Создать администратора (короткий путь, только суперадмин)
@router.post("/admin/admins", response_model=AdminUserListOut, status_code=status.HTTP_201_CREATED)
async def create_admin_short(
    payload: CreateAdminIn,
    actor: User = Depends(require_role(RoleName.SUPERADMIN)),
    actor_role: str = Depends(get_role_from_token),
    session: AsyncSession = Depends(get_session),
):
    return await AdminUserService(session).create_admin(payload, actor.id, actor_role)


# Удалить администратора — только суперадмин.
# Учётка не стирается, а деактивируется и обезличивается: на неё ссылаются
# журнал действий и обработанные заявки.
@router.delete("/admin/admins/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_admin(
    user_id: int,
    actor: User = Depends(require_role(RoleName.SUPERADMIN)),
    actor_role: str = Depends(get_role_from_token),
    session: AsyncSession = Depends(get_session),
):
    await AdminUserService(session).delete_admin(user_id, actor.id, actor_role)


# Детальная карточка администратора — ДОЛЖЕН быть ПОСЛЕ /admin/admins (без параметра)
@router.get("/admin/admins/{user_id}", response_model=AdminUserDetailOut)
async def get_admin(
    user_id: int,
    _: User = Depends(require_role(RoleName.SUPERADMIN)),
    session: AsyncSession = Depends(get_session),
):
    return await AdminUserService(session).get_user_detail(user_id, allowed_roles=("admin",))


# Подробнее о пользователе
@router.get("/admin/users/{user_id}", response_model=AdminUserDetailOut)
async def get_user(
    user_id: int,
    _: User = Depends(require_role(RoleName.ADMIN, RoleName.OPERATOR)),
    session: AsyncSession = Depends(get_session),
):
    return await AdminUserService(session).get_user_detail(user_id)

# Подтвердить аккаунт
@router.post("/admin/users/{user_id}/verify", status_code=status.HTTP_204_NO_CONTENT)
async def verify_user(
    user_id: int,
    actor: User = Depends(require_role(RoleName.ADMIN)),
    actor_role: str = Depends(get_role_from_token),
    session: AsyncSession = Depends(get_session),
):
    await AdminUserService(session).verify_user(user_id, actor.id, actor_role)

# Снять подтверждение
@router.post("/admin/users/{user_id}/unverify", status_code=status.HTTP_204_NO_CONTENT)
async def unverify_user(
    user_id: int,
    actor: User = Depends(require_role(RoleName.ADMIN)),
    actor_role: str = Depends(get_role_from_token),
    session: AsyncSession = Depends(get_session),
):
    await AdminUserService(session).unverify_user(user_id, actor.id, actor_role)

# Забанить
@router.post("/admin/users/{user_id}/ban", status_code=status.HTTP_204_NO_CONTENT)
async def ban_user(
    user_id: int,
    payload: BanUserIn,
    actor: User = Depends(require_role(RoleName.ADMIN)),
    actor_role: str = Depends(get_role_from_token),
    session: AsyncSession = Depends(get_session),
):
    await AdminUserService(session).ban_user(user_id, payload.reason, actor.id, actor_role)

# Удалить оператора
@router.delete("/admin/users/operators/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_operator(
    user_id: int,
    actor: User = Depends(require_role(RoleName.ADMIN)),
    actor_role: str = Depends(get_role_from_token),
    session: AsyncSession = Depends(get_session),
):
    await AdminUserService(session).delete_operator(user_id, actor.id, actor_role)


# Разбанить
@router.post("/admin/users/{user_id}/unban", status_code=status.HTTP_204_NO_CONTENT)
async def unban_user(
    user_id: int,
    actor: User = Depends(require_role(RoleName.ADMIN)),
    actor_role: str = Depends(get_role_from_token),
    session: AsyncSession = Depends(get_session),
):
    await AdminUserService(session).unban_user(user_id, actor.id, actor_role)

@router.post("/admin/cabinets/{cabinet_id}/users/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def add_user_to_cabinet(
    cabinet_id: int,
    user_id: int,
    actor: User = Depends(require_role(RoleName.ADMIN)),
    actor_role: str = Depends(get_role_from_token),
    session: AsyncSession = Depends(get_session),
):
    await AdminUserService(session).add_user_to_cabinet(cabinet_id, user_id, actor.id, actor_role)


# Отвязать ШУ, добавленный пользователем отдельно от проекта. Если доступ у
# него идёт через проект — 409, убрать можно только из проекта целиком, см.
# DELETE /admin/projects/{id}/users/{uid}.
@router.delete("/admin/cabinets/{cabinet_id}/users/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_user_from_cabinet(
    cabinet_id: int,
    user_id: int,
    payload: RemoveUserFromCabinetIn,
    actor: User = Depends(require_role(RoleName.ADMIN)),
    actor_role: str = Depends(get_role_from_token),
    session: AsyncSession = Depends(get_session),
):
    await AdminUserService(session).remove_user_from_cabinet(
        cabinet_id, user_id, payload.reason, actor.id, actor_role,
    )

# Все пользователи с доступом к шкафу: участники проекта, которому он
# принадлежит, и те, кто добавил именно этот ШУ отдельно.
@router.get("/admin/cabinets/{cabinet_id}/users", response_model=list[CabinetUserOut])
async def list_cabinet_users(
    cabinet_id: int,
    search: str | None = Query(None, min_length=1, max_length=200),
    user_type: Literal["individual", "organization"] | None = Query(None),
    access_source: Literal["project", "cabinet"] | None = Query(None),
    sort_by: Literal["added_at", "full_name", "phone"] = Query("added_at"),
    sort_order: Literal["asc", "desc"] = Query("desc"),
    _: User = Depends(require_role(RoleName.ADMIN, RoleName.OPERATOR)),
    session: AsyncSession = Depends(get_session),
):
    return await AdminUserService(session).list_cabinet_users(
        cabinet_id,
        search=search,
        user_type=user_type,
        access_source=access_source,
        sort_by=sort_by,
        sort_order=sort_order,
    )
