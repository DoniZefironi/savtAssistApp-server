import asyncio
import sys

from sqlalchemy import select

from app.core.constants import RoleName
from app.core.security import hash_password
from app.database import AsyncSessionLocal
from app.models.role import Role
from app.repositories.user import UserRepository


async def _create_staff(login: str, password: str, full_name: str | None, role_name: str) -> None:
    async with AsyncSessionLocal() as session:
        user_repo = UserRepository(session)

        existing = await user_repo.find_by_login(login)
        if existing is not None:
            print(f"Пользователь с логином '{login}' уже существует")
            return

        result = await session.execute(select(Role).where(Role.name == role_name))
        role = result.scalar_one_or_none()
        if role is None:
            print(f"Роль '{role_name}' не найдена в БД. Запусти миграции.")
            return

        await user_repo.create(
            login=login,
            full_name=full_name,
            hashed_password=hash_password(password),
            role_id=role.id,
            is_active=True,
            is_phone_verified=True,
        )
        await session.commit()
        print(f"{role_name.capitalize()} создан: {login}")


async def _import_bitrix_deals() -> None:
    from app.config import settings
    from app.services import bitrix_service
    from app.services.bitrix_webhook_service import upsert_project_from_deal

    created = updated = skipped = 0
    start: int | None = 0
    async with AsyncSessionLocal() as session:
        while start is not None:
            page, start = await bitrix_service.list_deals(start)
            for deal in page:
                project, was_created = await upsert_project_from_deal(session, deal)
                if project is None:
                    skipped += 1
                elif was_created:
                    created += 1
                else:
                    updated += 1

    print(f"Готово: создано {created}, обновлено {updated}, пропущено (номер не определился) {skipped}")
    if not settings.bitrix_production_years:
        print(
            "BITRIX_PRODUCTION_YEARS пуст — импортированы сделки за все годы. "
            "Чтобы взять только нужные, укажите, например, 25,26,27 и запустите заново."
        )


def _check_config() -> None:
    from app.config import settings
    from app.core.startup_checks import config_problems

    problems = config_problems(settings)
    if not problems:
        print("Настройки безопасности в порядке")
        return
    print("Найдены слабые места настроек:")
    for problem in problems:
        print(f"  - {problem}")
    sys.exit(1)


async def _regenerate_cabinet_qrs(
    *, dry_run: bool = False, force_all: bool = False, skip_nas: bool = False, nas_all: bool = False,
) -> None:
    from app.models.cabinets import Cabinet
    from app.services import project_code_service, project_folder_service

    # Проверяем, что ключ настроен заранее — до начала прохода по БД
    project_code_service.encrypt_cabinet_code("check")

    total = updated_db = already_encrypted = skipped_empty = updated_nas = 0
    to_refresh_ids: list[int] = []

    from collections import Counter

    nas_stats: Counter[str] = Counter()
    nas_samples: dict[str, str] = {}

    async with AsyncSessionLocal() as session:
        rows = (await session.execute(
            select(Cabinet).where(Cabinet.deleted_at.is_(None)).order_by(Cabinet.id)
        )).scalars().all()
        total = len(rows)

        for cabinet in rows:
            number = (cabinet.object_number or "").strip()
            if not number:
                skipped_empty += 1
                continue
            current_decoded = (
                project_code_service.decrypt_cabinet_code(cabinet.unique_code)
                if cabinet.unique_code else None
            )
            if not force_all and current_decoded == number:
                already_encrypted += 1
                continue
            updated_db += 1
            to_refresh_ids.append(cabinet.id)
            if not dry_run:
                cabinet.unique_code = project_code_service.encrypt_cabinet_code(number)

        if not dry_run and updated_db:
            await session.commit()

        if not dry_run and not skip_nas:
            # Проверяем PNG на NAS для всех активных ШУ с кодом: _save_cabinet_qr
            # сравнивает savt_qr_code в метаданных файла с текущим unique_code,
            # поэтому перезаписываются только устаревшие/отсутствующие PNG (идемпотентно).
            refreshed_cabs = (await session.execute(
                select(Cabinet).where(Cabinet.deleted_at.is_(None)).order_by(Cabinet.id)
            )).scalars().all()
            for cabinet in refreshed_cabs:
                st, detail = await project_folder_service.refresh_cabinet_qr_on_nas_detailed(
                    session, cabinet, ignore_sync_rules=nas_all, overwrite=force_all,
                )
                nas_stats[st] += 1
                if st not in nas_samples and detail:
                    nas_samples[st] = detail
            updated_nas = nas_stats["updated"]

    mode = "DRY-RUN (ничего не изменено)" if dry_run else "Готово"
    print(
        f"{mode}: активных ШУ={total}, "
        f"{'к перегенерации' if dry_run else 'обновлено в БД'}={updated_db}, "
        f"уже зашифровано={already_encrypted}, без номера={skipped_empty}"
        + ("" if dry_run or skip_nas else f", обновлено QR на NAS={updated_nas}")
    )
    if not dry_run and not skip_nas and nas_stats:
        details = ", ".join(f"{k}={v}" for k, v in sorted(nas_stats.items()))
        print(f"NAS детализация: {details}")
        for key in ("dir_missing", "sync_disallowed"):
            if key in nas_samples:
                print(f"  пример ({key}): {nas_samples[key]}")


def main():
    usage = (
        "Использование:\n"
        "  python -m app.cli create-superadmin <login> <password> [full_name]\n"
        "  python -m app.cli create-admin <login> <password> [full_name]\n"
        "  python -m app.cli create-operator <login> <password> [full_name]\n"
        "  python -m app.cli import-bitrix-deals\n"
        "  python -m app.cli regenerate-cabinet-qrs [--dry-run] [--all] [--skip-nas] [--nas-all]\n"
        "  python -m app.cli check-config"
    )

    if len(sys.argv) < 2:
        print(usage)
        sys.exit(1)

    command = sys.argv[1]

    if command == "check-config":
        _check_config()
        return

    if command == "import-bitrix-deals":
        asyncio.run(_import_bitrix_deals())
        return

    if command == "regenerate-cabinet-qrs":
        flags = set(sys.argv[2:])
        allowed = {"--dry-run", "--all", "--skip-nas", "--nas-all"}
        unknown = flags - allowed
        if unknown:
            print(f"Неизвестные флаги: {', '.join(sorted(unknown))}\n{usage}")
            sys.exit(1)
        asyncio.run(_regenerate_cabinet_qrs(
            dry_run="--dry-run" in flags,
            force_all="--all" in flags,
            skip_nas="--skip-nas" in flags,
            nas_all="--nas-all" in flags,
        ))
        return

    role_map = {
        "create-superadmin": RoleName.SUPERADMIN.value,
        "create-admin": RoleName.ADMIN.value,
        "create-operator": RoleName.OPERATOR.value,
    }
    if command not in role_map or len(sys.argv) < 4:
        print(usage)
        sys.exit(1)

    login = sys.argv[2]
    password = sys.argv[3]
    full_name = sys.argv[4] if len(sys.argv) > 4 else None
    asyncio.run(_create_staff(login, password, full_name, role_map[command]))


if __name__ == "__main__":
    main()
