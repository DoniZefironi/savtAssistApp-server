import logging
from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.models.project import Project
from app.models.user import User
from app.models.user_project import UserProject
from app.models.warranty_notif_log import ProjectWarrantyNotifLog
from app.services.notification_service import NotificationService
from app.utils.db import LOCAL_TZ

logger = logging.getLogger(__name__)

# Пороги предупреждений, дней до конца гарантии: за месяц, за 10 дней и за день
THRESHOLDS = [30, 10, 1]


def _days_label(days: int) -> str:
    if days % 10 == 1 and days % 100 != 11:
        return "день"
    if days % 10 in (2, 3, 4) and days % 100 not in (12, 13, 14):
        return "дня"
    return "дней"


async def _today(session: AsyncSession) -> date:
    """Сегодняшняя дата по Минску — гарантия считается по местным суткам."""
    return (await session.execute(select(func.date(func.timezone(LOCAL_TZ, func.now()))))).scalar_one()


async def _recipients(session: AsyncSession, project_id: int) -> list[int]:
    result = await session.execute(
        select(User.id)
        .join(UserProject, UserProject.user_id == User.id)
        .where(UserProject.project_id == project_id, User.is_active.is_(True))
        .order_by(User.id)
    )
    return list(result.scalars())


async def check_warranty_expiry() -> None:
    """Отправляет напоминания участникам объекта за 30, 10 и 1 день до конца."""
    async with AsyncSessionLocal() as session:
        today = await _today(session)
        end_day = func.date(func.timezone(LOCAL_TZ, Project.warranty_ends_at))
        rows = (await session.execute(
            select(Project.id, Project.production_number, Project.name, end_day)
            .where(
                Project.warranty_ends_at.is_not(None),
                end_day > today,
                end_day <= today + timedelta(days=max(THRESHOLDS)),
                Project.deleted_at.is_(None),
            )
            .order_by(Project.id)
        )).all()

        svc = NotificationService(session)
        for project_id, production_number, name, ends_on in rows:
            days_left = (ends_on - today).days
            threshold = min(t for t in THRESHOLDS if t >= days_left)
            # Если порог пропущен, отправляем одно актуальное напоминание и
            # отмечаем предыдущие пороги для этой даты окончания.
            claimed = await session.scalars(
                insert(ProjectWarrantyNotifLog)
                .values([
                    {"project_id": project_id, "ends_on": ends_on, "days_before": t}
                    for t in THRESHOLDS if t >= threshold
                ])
                .on_conflict_do_nothing()
                .returning(ProjectWarrantyNotifLog.days_before)
            )
            should_notify = threshold in claimed.all()
            await session.commit()
            if not should_notify:
                continue

            user_ids = await _recipients(session, project_id)
            project_label = production_number or name
            body = f"Гарантия объекта «{project_label}» истекает через {days_left} {_days_label(days_left)}"
            for user_id in user_ids:
                await svc.send(
                    user_id=user_id,
                    type_="warranty_expiring",
                    title="Гарантия истекает",
                    body=body,
                    data={"project_id": project_id, "days_left": days_left},
                )

            logger.info(
                "Warranty [%dd left, threshold %dd] project_id=%d notified %d user(s)",
                days_left, threshold, project_id, len(user_ids),
            )
