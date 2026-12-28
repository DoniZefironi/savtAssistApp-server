from datetime import datetime, timezone

from sqlalchemy import delete, exists, func, literal, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.cabinet_addition_request import CabinetAdditionRequest
from app.models.cabinet_tag import CabinetTag
from app.models.cabinet_user_settings import CabinetUserSettings
from app.models.cabinets import Cabinet
from app.models.cabinet_photo import CabinetPhoto
from app.models.document import Document
from app.models.service_request import ServiceRequest
from app.models.tag import Tag
from app.utils.db import any_of, fuzzy_condition, words_condition
from app.utils.search_labels import REQUEST_STATUS, label_condition
from app.models.user import User
from app.models.user_cabinet import UserCabinet
from app.models.user_project import UserProject
from app.repositories.base import BaseRepository
from app.repositories.user import UserRepository


# Условия "у ШУ есть теги/документы/фото/пользователи/сервисные заявки/статус гарантии",
# завязанные на Cabinet.id — переиспользуются и в CabinetRepository.search (WHERE по шкафам),
# и в ProjectRepository.search (EXISTS: у проекта есть хотя бы один подходящий шкаф).
def cabinet_match_conditions(
    tag_ids: list[int] | None = None,
    has_documents: bool | None = None,
    has_photos: bool | None = None,
    has_users: bool | None = None,
    has_service_requests: bool | None = None,
) -> list:
    conditions = []
    if tag_ids:
        tag_subq = (
            select(CabinetTag.cabinet_id)
            .where(CabinetTag.tag_id.in_(tag_ids))
            .distinct()
            .scalar_subquery()
        )
        conditions.append(Cabinet.id.in_(tag_subq))

    if has_documents is not None:
        doc_exists = exists(
            select(Document.id).where(Document.cabinet_id == Cabinet.id)
        )
        conditions.append(doc_exists if has_documents else ~doc_exists)

    if has_photos is not None:
        photo_exists = exists(
            select(CabinetPhoto.id).where(CabinetPhoto.cabinet_id == Cabinet.id)
        )
        conditions.append(photo_exists if has_photos else ~photo_exists)

    if has_users is not None:
        # Доступ выводится из проекта: "у ШУ есть пользователи" значит "у
        # проекта, которому принадлежит ШУ, есть хотя бы один участник"
        user_exists = exists(
            select(UserProject.id).where(UserProject.project_id == Cabinet.project_id)
        )
        conditions.append(user_exists if has_users else ~user_exists)

    if has_service_requests is not None:
        sr_exists = exists(
            select(ServiceRequest.id).where(ServiceRequest.cabinet_id == Cabinet.id)
        )
        conditions.append(sr_exists if has_service_requests else ~sr_exists)

    return conditions


class CabinetRepository(BaseRepository[Cabinet]):
    def __init__(self, session: AsyncSession):
        super().__init__(Cabinet, session)
    # Soft-delete: строка остаётся в БД (история сохраняется),
    # но перестаёт быть видна в поиске/списках/гео и не может быть привязана заново.
    async def soft_delete(self, cabinet: Cabinet) -> None:
        cabinet.deleted_at = datetime.now(timezone.utc)

    # Поиск ШУ по топику MQTT-контроллера — вебхук телеметрии не знает cabinet_id,
    # только топик как есть (см. Cabinet.mqtt_topic)
    async def get_by_mqtt_topic(self, topic: str) -> Cabinet | None:
        result = await self.session.execute(
            select(Cabinet).where(Cabinet.mqtt_topic == topic, Cabinet.deleted_at.is_(None))
        )
        return result.scalar_one_or_none()

    # Полностью настроенные под телеметрию ШУ (есть и брокер, и топик) — список
    # "куда подключаться", который забирает C#-прокси (см. GET /webhooks/telemetry/targets)
    async def list_telemetry_targets(self) -> list[Cabinet]:
        result = await self.session.execute(
            select(Cabinet).where(
                Cabinet.deleted_at.is_(None),
                Cabinet.mqtt_host.is_not(None),
                Cabinet.mqtt_port.is_not(None),
                Cabinet.mqtt_topic.is_not(None),
            )
        )
        return list(result.scalars().all())

    # поиск ШУ
    async def search(
        self,
        query: str | None = None,
        tag_ids: list[int] | None = None,
        has_documents: bool | None = None,
        has_photos: bool | None = None,
        has_users: bool | None = None,
        has_service_requests: bool | None = None,
        project_id: int | None = None,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        offset: int = 0,
        limit: int = 20,
    ) -> tuple[list[Cabinet], int]:
        # Удалённые ШУ не отображаются в общем списке/поиске
        conditions = [Cabinet.deleted_at.is_(None)]
        if query:
            conditions.append(fuzzy_condition(
                query,
                Cabinet.type, Cabinet.object_number, Cabinet.admin_internal_name,
                Cabinet.purpose, Cabinet.description, Cabinet.admin_comment,
            ))
        conditions.extend(cabinet_match_conditions(
            tag_ids=tag_ids, has_documents=has_documents, has_photos=has_photos,
            has_users=has_users, has_service_requests=has_service_requests,
        ))

        if project_id is not None:
            conditions.append(Cabinet.project_id == project_id)

        count_stmt = select(func.count(Cabinet.id))
        if conditions:
            count_stmt = count_stmt.where(*conditions)
        total = (await self.session.execute(count_stmt)).scalar() or 0

        sort_column = {
            "type": Cabinet.type,
            "object_number": Cabinet.object_number,
            "admin_internal_name": Cabinet.admin_internal_name,
            "purpose": Cabinet.purpose,
            "created_at": Cabinet.created_at,
        }.get(sort_by, Cabinet.created_at)

        stmt = select(Cabinet)
        if conditions:
            stmt = stmt.where(*conditions)
        stmt = stmt.order_by(sort_column.asc() if sort_order == "asc" else sort_column.desc())
        stmt = stmt.offset(offset).limit(limit)

        result = await self.session.execute(stmt)
        return list(result.scalars().all()), total

    # ШУ, привязанные к проекту. Без фильтров — для подсчёта cabinet_count и
    # каскадных операций по всем ШУ проекта. С фильтрами — для GET
    # /admin/projects/{id}, где cabinets в ответе уже должен быть отфильтрован
    # сервером теми же параметрами, что и общий список ШУ.
    async def list_by_project(
        self,
        project_id: int,
        tag_ids: list[int] | None = None,
        has_documents: bool | None = None,
        has_photos: bool | None = None,
        has_users: bool | None = None,
        has_service_requests: bool | None = None,
    ) -> list[Cabinet]:
        conditions = [Cabinet.project_id == project_id, Cabinet.deleted_at.is_(None)]
        conditions.extend(cabinet_match_conditions(
            tag_ids=tag_ids, has_documents=has_documents, has_photos=has_photos,
            has_users=has_users, has_service_requests=has_service_requests,
        ))
        result = await self.session.execute(select(Cabinet).where(*conditions))
        return list(result.scalars().all())

    # Кол-во живых ШУ сразу по нескольким проектам, одним запросом — вместо
    # N отдельных list_by_project в цикле (см. UserProjectService.list_projects:
    # иначе на каждый проект пользователя уходил бы отдельный запрос)
    async def count_by_projects(self, project_ids: list[int]) -> dict[int, int]:
        if not project_ids:
            return {}
        result = await self.session.execute(
            select(Cabinet.project_id, func.count(Cabinet.id))
            .where(Cabinet.project_id.in_(project_ids), Cabinet.deleted_at.is_(None))
            .group_by(Cabinet.project_id)
        )
        return dict(result.all())

    async def get_geo(
        self, has_open_requests: bool | None = None,
    ) -> list[tuple]:
        conditions = [Cabinet.deleted_at.is_(None)]

        if has_open_requests is not None:
            open_sr_exists = exists(
                select(ServiceRequest.id).where(
                    ServiceRequest.cabinet_id == Cabinet.id,
                    ServiceRequest.status == "open",
                )
            )
            conditions.append(open_sr_exists if has_open_requests else ~open_sr_exists)

        open_sr = exists(
            select(ServiceRequest.id).where(
                ServiceRequest.cabinet_id == Cabinet.id,
                ServiceRequest.status == "open",
            )
        ).label("has_open_requests")
        result = await self.session.execute(
            select(
                Cabinet.id,
                Cabinet.object_number,
                Cabinet.admin_internal_name,
                Cabinet.latitude,
                Cabinet.longitude,
                open_sr,
            )
            .where(*conditions)
        )
        return result.all()

    async def get_tags(self, cabinet_ids: list[int]) -> dict[int, list[Tag]]:
        if not cabinet_ids:
            return {}
        result = await self.session.execute(
            select(CabinetTag.cabinet_id, Tag)
            .join(Tag, Tag.id == CabinetTag.tag_id)
            .where(CabinetTag.cabinet_id.in_(cabinet_ids))
        )
        mapping: dict[int, list[Tag]] = {cid: [] for cid in cabinet_ids}
        for cabinet_id, tag in result.all():
            mapping[cabinet_id].append(tag)
        return mapping

    async def set_tags(self, cabinet_id: int, tag_ids: list[int]) -> None:
        await self.session.execute(
            delete(CabinetTag).where(CabinetTag.cabinet_id == cabinet_id)
        )
        for tag_id in tag_ids:
            self.session.add(CabinetTag(cabinet_id=cabinet_id, tag_id=tag_id))
        await self.session.flush()

    # --- Доступ ---
    # Доступ к ШУ даёт любое из двух: членство в проекте ШУ (UserProject) ИЛИ
    # прямое владение (UserCabinet, см. app/models/user_cabinet.py — ШУ
    # добавлен отдельно по своему QR, без проекта). Оба — outer join с
    # условием по user_id прямо в ON, а не в WHERE: иначе при project_id=None
    # (ничейный/ещё не слитый с проектом ШУ) обычный join потерял бы строку
    # целиком, даже если доступ есть через UserCabinet
    async def list_accessible_for_user(self, user_id: int) -> list[Cabinet]:
        result = await self.session.execute(
            select(Cabinet)
            .outerjoin(
                UserProject,
                (UserProject.project_id == Cabinet.project_id) & (UserProject.user_id == user_id),
            )
            .outerjoin(
                UserCabinet,
                (UserCabinet.cabinet_id == Cabinet.id) & (UserCabinet.user_id == user_id),
            )
            .where(
                or_(UserProject.id.isnot(None), UserCabinet.id.isnot(None)),
                Cabinet.deleted_at.is_(None),
            )
            .order_by(Cabinet.created_at.desc())
        )
        return list(result.scalars().all())

    async def get_accessible_for_user(
        self, user_id: int, cabinet_id: int, *, for_update: bool = False,
    ) -> Cabinet | None:
        statement = (
            select(Cabinet)
            .outerjoin(
                UserProject,
                (UserProject.project_id == Cabinet.project_id) & (UserProject.user_id == user_id),
            )
            .outerjoin(
                UserCabinet,
                (UserCabinet.cabinet_id == Cabinet.id) & (UserCabinet.user_id == user_id),
            )
            .where(
                or_(UserProject.id.isnot(None), UserCabinet.id.isnot(None)),
                Cabinet.id == cabinet_id,
                Cabinet.deleted_at.is_(None),
            )
        )
        if for_update:
            statement = statement.with_for_update(of=Cabinet).execution_options(populate_existing=True)
        return (await self.session.execute(statement)).scalar_one_or_none()

    async def user_has_access(self, user_id: int, cabinet_id: int) -> bool:
        return await self.get_accessible_for_user(user_id, cabinet_id) is not None

    # Поиск ШУ по коду из QR самостоятельного добавления, см. Cabinet.unique_code
    async def find_by_code(self, unique_code: str) -> Cabinet | None:
        result = await self.session.execute(
            select(Cabinet).where(
                Cabinet.unique_code == unique_code,
                Cabinet.deleted_at.is_(None),
            )
        )
        return result.scalar_one_or_none()

    async def list_ids_by_legacy_qr_url(self, url: str) -> list[int]:
        result = await self.session.scalars(
            select(Cabinet.id).where(Cabinet.legacy_qr_url == url, Cabinet.deleted_at.is_(None))
        )
        return list(result)

    # Пользователи с доступом к ШУ — участники проекта, которому принадлежит
    # шкаф (если есть), ОБЪЕДИНЁННЫЕ с теми, у кого прямое владение (UserCabinet,
    # см. app/models/user_cabinet.py). Пользователь, у которого есть оба пути
    # разом (не должно происходить после слияния, см. UserProjectService.add_by_qr,
    # но на всякий случай), встречается в результате один раз.
    async def list_users_with_access(self, cabinet_id: int) -> list[tuple[User, datetime]]:
        rows = await self.list_users_with_access_detailed(
            cabinet_id, sort_by="added_at", sort_order="asc",
        )
        return [(user, added_at) for user, added_at, _ in rows]

    # Расширенный список пользователей с доступом к ШУ для админ-панели:
    # возвращает источник доступа ("project" | "cabinet"), поддерживает поиск,
    # фильтрацию и сортировку. Если пользователь дошёл обоими путями разом —
    # считается "project" (точечно из ШУ его всё равно не убрать без выхода из проекта).
    async def list_users_with_access_detailed(
        self,
        cabinet_id: int,
        *,
        search: str | None = None,
        user_type: str | None = None,
        access_source: str | None = None,
        sort_by: str = "added_at",
        sort_order: str = "desc",
    ) -> list[tuple[User, datetime, str]]:
        cabinet = await self.get_by_id(cabinet_id)
        if cabinet is None:
            return []

        user_conditions = []
        if user_type:
            user_conditions.append(User.user_type == user_type)
        if search and search.strip():
            def _word(word: str):
                parts = [fuzzy_condition(word, User.full_name, User.phone)]
                if word.isdigit():
                    val = int(word)
                    if val <= 2_147_483_647:
                        parts.append(User.id == val)
                return any_of(*parts)
            user_conditions.append(words_condition(search.strip(), _word))

        by_user_id: dict[int, tuple[User, datetime, str]] = {}
        if cabinet.project_id is not None:
            result = await self.session.execute(
                select(User, UserProject.added_at)
                .join(UserProject, UserProject.user_id == User.id)
                .where(UserProject.project_id == cabinet.project_id, *user_conditions)
            )
            for user, added_at in result.all():
                by_user_id[user.id] = (user, added_at, "project")
        if access_source != "project":
            result = await self.session.execute(
                select(User, UserCabinet.added_at)
                .join(UserCabinet, UserCabinet.user_id == User.id)
                .where(UserCabinet.cabinet_id == cabinet_id, *user_conditions)
            )
            for user, added_at in result.all():
                by_user_id.setdefault(user.id, (user, added_at, "cabinet"))

        rows = list(by_user_id.values())
        if access_source is not None:
            rows = [r for r in rows if r[2] == access_source]

        def _sort_val(row: tuple[User, datetime, str]):
            user, added_at, _ = row
            if sort_by == "full_name":
                return user.full_name.lower() if user.full_name is not None else None
            if sort_by == "phone":
                return user.phone.lower() if user.phone is not None else None
            return added_at

        non_null = [r for r in rows if _sort_val(r) is not None]
        nulls = [r for r in rows if _sort_val(r) is None]
        non_null.sort(key=lambda r: r[0].id)
        non_null.sort(key=_sort_val, reverse=(sort_order == "desc"))
        nulls.sort(key=lambda r: r[0].id)
        return non_null + nulls


class UserCabinetRepository:
    """Прямое владение ШУ в обход проекта, см. app/models/user_cabinet.py."""
    def __init__(self, session: AsyncSession):
        self.session = session

    async def find(self, user_id: int, cabinet_id: int) -> UserCabinet | None:
        result = await self.session.execute(
            select(UserCabinet).where(
                UserCabinet.user_id == user_id,
                UserCabinet.cabinet_id == cabinet_id,
            )
        )
        return result.scalar_one_or_none()

    async def link_missing(self, user_id: int, cabinet_ids: list[int]) -> list[int]:
        await UserRepository(self.session).lock_memberships(user_id)
        has_project_access = exists(
            select(UserProject.id).where(
                UserProject.user_id == user_id, UserProject.project_id == Cabinet.project_id,
            )
        )
        candidates = select(literal(user_id), Cabinet.id).where(
            Cabinet.id.in_(cabinet_ids), Cabinet.deleted_at.is_(None), ~has_project_access,
        ).order_by(Cabinet.id)
        added = await self.session.scalars(
            insert(UserCabinet)
            .from_select(["user_id", "cabinet_id"], candidates)
            .on_conflict_do_nothing(constraint="uq_user_cabinet")
            .returning(UserCabinet.cabinet_id)
        )
        return list(added)

    async def delete(self, obj: UserCabinet) -> None:
        await self.session.delete(obj)
        await self.session.flush()

    # ШУ, добавленные пользователем отдельно (для карточки пользователя в
    # админке) — вместе с самим ШУ, удалённые (soft-delete) не показываем
    async def list_with_cabinets(self, user_id: int) -> list[tuple[UserCabinet, Cabinet]]:
        result = await self.session.execute(
            select(UserCabinet, Cabinet)
            .join(Cabinet, Cabinet.id == UserCabinet.cabinet_id)
            .where(UserCabinet.user_id == user_id, Cabinet.deleted_at.is_(None))
            .order_by(UserCabinet.added_at.desc())
        )
        return result.all()

    # ШУ этого проекта, которыми пользователь уже владеет напрямую — нужно
    # при добавлении проекта по QR, чтобы слить прямое владение в членство
    # (см. UserProjectService.add_by_qr) и не держать два параллельных пути
    # доступа к одному и тому же ШУ разом
    async def list_for_user_in_cabinets(self, user_id: int, cabinet_ids: list[int]) -> list[UserCabinet]:
        if not cabinet_ids:
            return []
        result = await self.session.execute(
            select(UserCabinet).where(
                UserCabinet.user_id == user_id,
                UserCabinet.cabinet_id.in_(cabinet_ids),
            )
        )
        return list(result.scalars().all())


class CabinetUserSettingsRepository:
    """Личная персонализация ШУ (custom_name/custom_comment) — без семантики
    доступа, см. app/models/cabinet_user_settings.py."""
    def __init__(self, session: AsyncSession):
        self.session = session

    async def get(self, user_id: int, cabinet_id: int) -> CabinetUserSettings | None:
        result = await self.session.execute(
            select(CabinetUserSettings).where(
                CabinetUserSettings.user_id == user_id,
                CabinetUserSettings.cabinet_id == cabinet_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_map_for_user(self, user_id: int, cabinet_ids: list[int]) -> dict[int, CabinetUserSettings]:
        if not cabinet_ids:
            return {}
        result = await self.session.execute(
            select(CabinetUserSettings).where(
                CabinetUserSettings.user_id == user_id,
                CabinetUserSettings.cabinet_id.in_(cabinet_ids),
            )
        )
        return {s.cabinet_id: s for s in result.scalars().all()}

    async def get_map_for_cabinet(self, cabinet_id: int, user_ids: list[int]) -> dict[int, CabinetUserSettings]:
        if not user_ids:
            return {}
        result = await self.session.execute(
            select(CabinetUserSettings).where(
                CabinetUserSettings.cabinet_id == cabinet_id,
                CabinetUserSettings.user_id.in_(user_ids),
            )
        )
        return {s.user_id: s for s in result.scalars().all()}

    async def upsert(self, user_id: int, cabinet_id: int, data: dict) -> CabinetUserSettings:
        obj = await self.get(user_id, cabinet_id)
        if obj is None:
            obj = CabinetUserSettings(user_id=user_id, cabinet_id=cabinet_id, **data)
            self.session.add(obj)
        else:
            for k, v in data.items():
                setattr(obj, k, v)
        await self.session.flush()
        return obj


class CabinetRequestRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def find_pending_addition(self, user_id: int) -> CabinetAdditionRequest | None:
        result = await self.session.execute(
            select(CabinetAdditionRequest).where(
                CabinetAdditionRequest.user_id == user_id,
                CabinetAdditionRequest.status == "pending",
            )
        )
        return result.scalar_one_or_none()

    async def create_addition(
        self, user_id: int, project_id: int, photo_url: str, user_comment: str | None = None
    ) -> CabinetAdditionRequest:
        obj = CabinetAdditionRequest(
            user_id=user_id,
            project_id=project_id,
            photo_url=photo_url,
            user_comment=user_comment,
        )
        self.session.add(obj)
        await self.session.flush()
        return obj

    async def get_addition(self, request_id: int) -> CabinetAdditionRequest | None:
        result = await self.session.execute(
            select(CabinetAdditionRequest).where(CabinetAdditionRequest.id == request_id)
        )
        return result.scalar_one_or_none()

    async def list_additions(
        self,
        status: str | None = None,
        resolved_by_admin_id: int | None = None,
        search: str | None = None,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        offset: int = 0,
        limit: int = 20,
    ) -> tuple[list, int]:
        conditions = []
        if status:
            conditions.append(CabinetAdditionRequest.status == status)
        if resolved_by_admin_id is not None:
            conditions.append(CabinetAdditionRequest.resolved_by_admin_id == resolved_by_admin_id)
        if search:
            conditions.append(words_condition(search, lambda word: any_of(
                fuzzy_condition(
                    word,
                    User.full_name, User.phone, User.organization_name,
                    CabinetAdditionRequest.user_comment, CabinetAdditionRequest.admin_response,
                ),
                label_condition(word, CabinetAdditionRequest.status, REQUEST_STATUS),
            )))

        count_stmt = select(func.count(CabinetAdditionRequest.id)).join(User, User.id == CabinetAdditionRequest.user_id)
        if conditions:
            count_stmt = count_stmt.where(*conditions)
        total = (await self.session.execute(count_stmt)).scalar() or 0

        _sort_col = {
            "created_at": CabinetAdditionRequest.created_at,
            "resolved_at": CabinetAdditionRequest.resolved_at,
            "status": CabinetAdditionRequest.status,
            "user_full_name": User.full_name,
        }.get(sort_by, CabinetAdditionRequest.created_at)
        order = _sort_col.asc() if sort_order == "asc" else _sort_col.desc()

        stmt = select(CabinetAdditionRequest, User).join(User, User.id == CabinetAdditionRequest.user_id)
        if conditions:
            stmt = stmt.where(*conditions)
        result = await self.session.execute(stmt.order_by(order).offset(offset).limit(limit))
        return result.all(), total
