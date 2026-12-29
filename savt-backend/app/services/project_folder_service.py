import asyncio
import io
import logging
import os
import re
import shutil
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from PIL import Image, PngImagePlugin
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.background import spawn
from app.config import settings
from app.database import AsyncSessionLocal
from app.models.cabinet_photo import CabinetPhoto
from app.models.cabinets import Cabinet
from app.models.document import Document
from app.models.project import Project
from app.repositories.cabinet import CabinetRepository
from app.repositories.document import DocumentRepository
from app.repositories.project import ProjectRepository
from app.services.qr_service import addition_qr_url, generate_qr
from app.services.upload_service import UPLOAD_ROOT, save_local_file
from app.utils.project_year import project_year

logger = logging.getLogger(__name__)

# Шаблонная структура папок проекта (см. README) — пути относительно корня проекта.
# _Проект, _Программа и _Доп.информация — чисто проектные, без подпапок ШУ.
TEMPLATE_SUBFOLDERS = [
    "_Проект",
    "_Программа/SCADA",
    "_Программа/ПЛК",
    "_Программа/HMI",
    "_Маркировка",
    "_Руководство",
    "Фото",
    "_Доп.информация",
    "Переписка",
]

# Категории, у которых внутри — своя подпапка для каждого ШУ проекта (имя папки —
# _cabinet_folder_name). Единой папки-дубликата всего шаблона на ШУ нет:
# подпапки ШУ разбросаны по этим четырём проектным категориям.
CABINET_CATEGORIES = ["_Маркировка", "_Руководство", "Фото", "Переписка"]
# Общие каталоги макетов в _Маркировка проекта.
_SHARED_MARKING_FOLDERS = ("Coral", "Облако", "Wago")

_CHAT_TITLES = {
    "project": "Чат проекта",
    "cabinet": "Чат ШУ",
    "support": "Чат поддержки",
}

# Прежние имена QR проекта. Без производственного номера оставляем общее имя.
_QR_FILENAME = "QR_SAVTASSIST.png"
_LEGACY_QR_FILENAME = "QR.png"
_INVALID_CHARS_RE = re.compile(r'[\\/:*?"<>|]')
# Синхронизация продолжается ещё столько дней после истечения гарантии — если
# гарантию продлят позже, синхронизация возобновится сама при следующем прогоне
_GRACE_DAYS = 7
# Запас на грубость mtime у сетевых шар/старых ФС — разница меньше этого не
# считается изменением содержимого фото на NAS
_MTIME_EPSILON_SECONDS = 2.0


def year_allowed(project: Project) -> bool:
    """Входит ли год проекта в PROJECT_FOLDERS_YEARS (пусто — любой год). Годы пишут двумя
    цифрами (26) или четырьмя (2026)."""
    years = {int(y) % 100 for y in settings.project_folders_years.split(",") if y.strip().isdigit()}
    return not years or project_year(project) % 100 in years


def sync_allowed(project: Project) -> bool:
    """Синхронизировать ли папку этого проекта. Только проекты нужных лет (year_allowed).
    В режиме full — любую их папку. В create_only (и при любом другом значении режима) —
    только ту, которую завёл сам сервер (folder_managed): рабочие папки, созданные людьми,
    сервер не читает и не меняет."""
    if not settings.project_folders_root or not year_allowed(project):
        return False
    return settings.project_folders_mode == "full" or project.folder_managed


def sanitize_folder_name(name: str) -> str:
    cleaned = _INVALID_CHARS_RE.sub("_", name).strip().rstrip(".")
    return (cleaned or "Без_названия")[:150]


# Название сделки из Bitrix начинается с двухзначного года ("26_052 ЖК Сосны,
# ул. Ленина 5") — для папки на NAS это лишнее: она и так лежит внутри годовой
# папки верхнего уровня (см. _year_folder_name, "!2026"). Отрезаем только этот
# префикс, остальное (номер объекта, описание) остаётся как в названии сделки
_YEAR_PREFIX_RE = re.compile(r"^\d{2}_")


def strip_year_prefix(name: str) -> str:
    return _YEAR_PREFIX_RE.sub("", name, count=1)


def _mirrored_filename(title: str, file_url: str | None) -> str:
    ext = Path(file_url).suffix if file_url else ""
    return sanitize_folder_name(title) + ext


def is_sync_eligible(project: Project) -> bool:
    """Без срока гарантии папка участвует в ночной синхронизации."""
    deadline = project.warranty_ends_at
    return deadline is None or deadline + timedelta(days=_GRACE_DAYS) >= datetime.now(timezone.utc)


def _year_folder_name(project: Project) -> str:
    """Годовая папка верхнего уровня — "!2026". Так же разложено в Bitrix.

    Год считает project_year() — то же правило, что у фильтра и сортировки по
    году в списке проектов: папка на диске и выдача не должны расходиться.

    Восклицательный знак — чтобы годовые папки всплывали над остальным
    содержимым при сортировке по имени."""
    return f"!{project_year(project)}"


async def _parent_root_path(project: Project, project_repo: ProjectRepository) -> Path:
    ancestors = await project_repo.get_ancestors(project.id)
    # Годовую папку определяет корень ветки: вложенный проект живёт внутри
    # родителя и не должен уезжать в другой год, даже если номера разошлись
    root = Path(settings.project_folders_root) / _year_folder_name(
        ancestors[0] if ancestors else project
    )
    for ancestor in ancestors:
        root = root / (ancestor.folder_name or sanitize_folder_name(strip_year_prefix(ancestor.name)))
    return root


async def _legacy_parent_root_path(project: Project, project_repo: ProjectRepository) -> Path:
    """Старое (плоское) расположение папки — в корне, без годовой папки. Нужно
    ровно один раз на проект, чтобы найти её и перенести (см. sync_project_folder)."""
    ancestors = await project_repo.get_ancestors(project.id)
    root = Path(settings.project_folders_root)
    for ancestor in ancestors:
        root = root / (ancestor.folder_name or sanitize_folder_name(ancestor.name))
    return root


async def _project_root_path(project: Project, project_repo: ProjectRepository) -> Path:
    parent_root = await _parent_root_path(project, project_repo)
    return parent_root / (project.folder_name or sanitize_folder_name(strip_year_prefix(project.name)))


# Номер в начале названия папки ("240 Могилевский ДСК ..." → "240"): остальная часть названия
# у рабочих папок пишется вручную и с названием проекта не совпадает
_LEADING_NUMBER_RE = re.compile(r"^(\d+)(?=\s|$)")


def _leading_number(name: str) -> str | None:
    match = _LEADING_NUMBER_RE.match(name)
    return match.group(1) if match else None


async def _folders_with_same_number(root: Path) -> list[Path]:
    """Папки рядом с root (в той же родительской), чьё название начинается с того же номера."""
    number = _leading_number(root.name)
    if number is None:
        return []

    def _scan() -> list[Path]:
        if not root.parent.is_dir():
            return []
        return [p for p in root.parent.iterdir() if p.is_dir() and _leading_number(p.name) == number]

    return await asyncio.to_thread(_scan)


async def _ensure_structure(root: Path) -> None:
    await asyncio.to_thread(root.mkdir, parents=True, exist_ok=True)
    for sub in TEMPLATE_SUBFOLDERS:
        await asyncio.to_thread((root / sub).mkdir, parents=True, exist_ok=True)

    def ensure_shared_marking() -> None:
        marking = root / "_Маркировка"
        # На старой шаре уже может быть WAGO. Сохраняем существующий регистр.
        existing = {entry.name.casefold() for entry in marking.iterdir() if entry.is_dir()}
        for folder in _SHARED_MARKING_FOLDERS:
            if folder.casefold() not in existing:
                (marking / folder).mkdir(exist_ok=True)

    await asyncio.to_thread(ensure_shared_marking)


async def _ensure_cabinet_structure(root: Path, cabinet: Cabinet) -> None:
    """Создаёт папки ШУ по категориям и сохраняет QR в его разделе маркировки."""
    name = _cabinet_folder_name(cabinet)
    for category in CABINET_CATEGORIES:
        await asyncio.to_thread((root / category / name).mkdir, parents=True, exist_ok=True)

    if cabinet.unique_code:
        await asyncio.to_thread(_save_cabinet_qr, root / "_Маркировка" / name, cabinet)


def _save_cabinet_qr(directory: Path, cabinet: Cabinet, *, overwrite: bool = False) -> bool:
    number = sanitize_folder_name(cabinet.object_number or "ШУ")
    owner = str(cabinet.id)
    dest = directory / f"QR_SAVTASSIST_{number}.png"
    fallback = directory / f"QR_SAVTASSIST_{number}_{owner}.png"
    legacy = directory / f"QR_SAVTASSIST_{owner}.png"
    owner_key = "savt_cabinet_id"
    code_key = "savt_qr_code"
    image = None
    written = False

    def _render_with_meta() -> bytes:
        nonlocal image
        if image is None:
            image = generate_qr(addition_qr_url("cabinet", cabinet.unique_code))
        metadata = PngImagePlugin.PngInfo()
        metadata.add_text(owner_key, owner)
        if cabinet.unique_code:
            metadata.add_text(code_key, cabinet.unique_code)
        with Image.open(io.BytesIO(image)) as qr, io.BytesIO() as output:
            qr.save(output, format="PNG", pnginfo=metadata)
            return output.getvalue()

    for path in (dest, fallback):
        needs_replace = False
        try:
            with Image.open(path) as existing:
                existing_owner = existing.info.get(owner_key)
                existing_code = existing.info.get(code_key)
            if existing_owner == owner:
                if not overwrite and existing_code == cabinet.unique_code:
                    break
                needs_replace = True
            elif path == legacy:
                image = generate_qr(addition_qr_url("cabinet", cabinet.unique_code))
                if path.read_bytes() == image:
                    return False
                continue
            else:
                continue
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            continue

        if needs_replace:
            # Файл уже закрыт (вышли из with Image.open), иначе на SMB/CIFS
            # Windows-шаре os.replace поверх открытого дескриптора падает с OSError
            try:
                _replace_qr_file(path, _render_with_meta())
                written = True
                break
            except OSError:
                logger.exception("Не удалось обновить QR-файл %s для ШУ %s", path, cabinet.id)
                return False

        if not _write_new_qr_file(path, _render_with_meta()):
            continue
        written = True
        break
    else:
        logger.warning("Не удалось сохранить QR для ШУ %s: имена файлов заняты", cabinet.id)
        return False

    if legacy not in (dest, fallback) and legacy.is_file():
        if image is None:
            image = generate_qr(addition_qr_url("cabinet", cabinet.unique_code))
        if legacy.read_bytes() == image:
            legacy.unlink(missing_ok=True)
    return written


def _replace_qr_file(path: Path, payload: bytes) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".qr_tmp_", suffix=".png")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
        try:
            os.replace(tmp_name, path)
        except OSError:
            # На некоторых CIFS/SMB-монтированиях rename поверх существующего
            # файла запрещён — пишем поверх напрямую и убираем временный файл
            Path(tmp_name).unlink(missing_ok=True)
            path.write_bytes(payload)
    except OSError:
        Path(tmp_name).unlink(missing_ok=True)
        raise


async def refresh_cabinet_qr_on_nas_detailed(
    session: AsyncSession,
    cabinet: Cabinet,
    *,
    ignore_sync_rules: bool = False,
    overwrite: bool = False,
) -> tuple[str, str | None]:
    """Обновляет PNG-файл QR-кода ШУ на NAS и возвращает (status, detail):
    'updated' | 'unchanged' | 'no_project' | 'sync_disallowed' | 'dir_missing' | 'no_root'."""
    if not settings.project_folders_root:
        return "no_root", None
    if not cabinet.unique_code or cabinet.project_id is None:
        return "no_project", None
    project_repo = ProjectRepository(session)
    project = await project_repo.get_by_id(cabinet.project_id)
    if project is None or project.deleted_at is not None:
        return "no_project", None
    if not ignore_sync_rules and not sync_allowed(project):
        return "sync_disallowed", f"project={project.id} year={project_year(project)}"
    root = await _project_root_path(project, project_repo)
    if not await asyncio.to_thread(root.is_dir):
        return "dir_missing", str(root)
    name = cabinet.folder_name or _cabinet_folder_name(cabinet)
    marking_dir = root / "_Маркировка" / name
    await asyncio.to_thread(marking_dir.mkdir, parents=True, exist_ok=True)
    written = await asyncio.to_thread(_save_cabinet_qr, marking_dir, cabinet, overwrite=overwrite)
    return ("updated" if written else "unchanged"), str(marking_dir)


async def refresh_cabinet_qr_on_nas(
    session: AsyncSession,
    cabinet: Cabinet,
    *,
    ignore_sync_rules: bool = False,
    overwrite: bool = False,
) -> bool:
    """Обновляет PNG-файл QR-кода ШУ на NAS (если папка проекта существует).
    Возвращает True, если файл на диске создан или перезаписан."""
    status, _ = await refresh_cabinet_qr_on_nas_detailed(
        session, cabinet, ignore_sync_rules=ignore_sync_rules, overwrite=overwrite,
    )
    return status == "updated"


def _write_new_qr_file(path: Path, image: bytes) -> bool:
    try:
        file = path.open("xb")
    except FileExistsError:
        return False
    try:
        with file:
            file.write(image)
    except OSError:
        path.unlink(missing_ok=True)
        raise
    return True


async def mirror_document_to_nas(dest_dir: Path, document: Document) -> None:
    if not document.file_url:
        return
    src = UPLOAD_ROOT / document.file_url.removeprefix("/static/")
    if not await asyncio.to_thread(src.exists):
        return
    dest = dest_dir / _mirrored_filename(document.title, document.file_url)
    await asyncio.to_thread(shutil.copy2, src, dest)


async def remove_document_from_nas(dest_dir: Path, title: str, file_url: str | None) -> None:
    dest = dest_dir / _mirrored_filename(title, file_url)
    if await asyncio.to_thread(dest.exists):
        await asyncio.to_thread(dest.unlink)


async def write_project_qr(root: Path, project: Project) -> None:
    """Сохраняет QR добавления проекта под его производственным номером."""
    directory = root / "_Маркировка"
    number = (project.production_number or "").strip()
    filename = f"QR_SAVTASSIST_{sanitize_folder_name(number)}.png" if number else _QR_FILENAME
    dest = directory / filename
    url = addition_qr_url("project", project.unique_code)

    def save() -> None:
        if dest.is_file():
            return
        image = generate_qr(url)
        for name in (_QR_FILENAME, _LEGACY_QR_FILENAME):
            old_path = directory / name
            if old_path == dest:
                continue
            try:
                with old_path.open("rb") as old_file:
                    same_qr = old_file.read(len(image) + 1) == image
                if same_qr:
                    old_path.rename(dest)
                    return
            except (FileNotFoundError, IsADirectoryError):
                continue
            except FileExistsError:
                return
        _write_new_qr_file(dest, image)

    await asyncio.to_thread(save)


async def create_project_folder_structure(project: Project, project_repo: ProjectRepository) -> None:
    if not settings.project_folders_root:
        logger.info("project_folders_root не настроен — пропускаю создание папки (project_id=%s)", project.id)
        return
    if not year_allowed(project):
        logger.info("Год проекта %s не входит в PROJECT_FOLDERS_YEARS — папку не завожу", project.id)
        return
    root = await _project_root_path(project, project_repo)
    existed = await asyncio.to_thread(root.exists)
    if settings.project_folders_mode != "full":
        # В create_only папка с тем же именем или с тем же начальным номером — чужая рабочая:
        # в неё не дописываем ни подпапки шаблона, ни QR, рядом свою не заводим, и
        # синхронизироваться она не будет
        if existed:
            logger.info("Папка проекта %s уже есть (%s), режим create_only — не трогаю", project.id, root)
            return
        same_number = await _folders_with_same_number(root)
        if same_number:
            logger.info(
                "Для проекта %s в %s уже есть папка с тем же номером (%s), режим create_only — "
                "свою не завожу", project.id, root.parent, ", ".join(p.name for p in same_number),
            )
            return
    await _ensure_structure(root)
    await write_project_qr(root, project)
    if not existed:
        project.folder_managed = True
        await project_repo.session.commit()


async def _relocate_folder(
    project: Project, project_repo: ProjectRepository, target: Path,
) -> None:
    """Подтягивает папку проекта на её текущее место: переименование при смене
    названия и переезд в годовую папку у проектов, заведённых до её появления.

    Оба случая — одно и то же действие (rename), поэтому и обрабатываются вместе:
    иначе переименованный до переезда проект нашёлся бы только под старым именем
    в старом месте, и сверка завела бы рядом пустую папку. В пределах одной шары
    это перемещение записи каталога, файлы никуда не копируются."""
    if await asyncio.to_thread(target.exists):
        return

    # Имя, под которым папка лежит сейчас. Если folder_name пуст, папку нам никто
    # не создавал — забирать из корня что-то одноимённое наугад нельзя
    current_name = project.folder_name
    if not current_name:
        return

    # Одноимённая папка в общем корне при дубле названий досталась бы тому
    # проекту, который синхронизируется первым, вместе с чужими файлами
    if await project_repo.count_active_by_folder_name(current_name) > 1:
        logger.warning(
            "Папку проекта %s (%r) не переношу: такое же имя ещё у одного активного "
            "проекта, какая из них чья — по имени не определить. Перенесите вручную.",
            project.id, current_name,
        )
        return

    legacy_root = await _legacy_parent_root_path(project, project_repo)
    # Сначала то же место под старым именем (переименование), потом старое
    # плоское расположение без годовой папки (переезд) — второе бывает ровно
    # один раз на проект
    for source in (target.parent / current_name, legacy_root / current_name):
        if source == target or not await asyncio.to_thread(source.is_dir):
            continue
        try:
            await asyncio.to_thread(target.parent.mkdir, parents=True, exist_ok=True)
            await asyncio.to_thread(source.rename, target)
            logger.info("Папка проекта %s перенесена: %s → %s", project.id, source, target)
        except OSError:
            logger.exception("Не удалось перенести папку проекта %s из %s", project.id, source)
        return


async def relocate_project_folder(session: AsyncSession, project: Project) -> None:
    """Только переезд папки в её годовую, без остальной сверки. Для проектов, у
    которых гарантия истекла: раскладку им поправить надо, а перечитывать чаты,
    фото и документы — уже незачем.

    Пустых папок не создаёт: если папки на диске нет, значит проект заводился
    без NAS, и незачем плодить пустышки на каждый архивный проект."""
    if not sync_allowed(project):
        return
    project_repo = ProjectRepository(session)
    new_name = sanitize_folder_name(strip_year_prefix(project.name))
    parent_root = await _parent_root_path(project, project_repo)
    target = parent_root / new_name
    if await asyncio.to_thread(target.exists):
        return
    await _relocate_folder(project, project_repo, target)
    if await asyncio.to_thread(target.is_dir):
        project.folder_name = new_name
        await session.commit()


async def sync_project_folder(
    session: AsyncSession, project: Project, *, emit_events: bool = True,
) -> dict[str, int]:
    """Структурная сверка + сверка документов и фото проекта с их зеркалом на NAS.
    Подтягивает папку на её место (переименование при смене названия, переезд в
    годовую папку у старых проектов), досоздаёт недостающие подпапки шаблона,
    докопировает отсутствующие документы проекта и его ШУ в «_Руководство»
    (Document.project_id / Document.cabinet_id), а также заводит документы и
    фото на файлы, которые положили в папку проекта/ШУ напрямую, минуя
    приложение (см. import_new_files_from_nas, import_new_photos_from_nas)."""
    counts = {"docs_imported": 0, "photos_imported": 0, "photos_removed": 0}
    if not sync_allowed(project):
        return counts

    project_repo = ProjectRepository(session)
    parent_root = await _parent_root_path(project, project_repo)
    new_name = sanitize_folder_name(strip_year_prefix(project.name))

    root = parent_root / new_name
    await _relocate_folder(project, project_repo, root)
    project.folder_name = new_name
    await _ensure_structure(root)

    await write_project_qr(root, project)

    doc_repo = DocumentRepository(session)

    # Уровень проекта: его собственные документы — прямо в «_Руководство»
    project_guide_dir = root / "_Руководство"
    project_docs, _ = await doc_repo.list_admin(project_id=project.id, limit=10_000)
    for doc in project_docs:
        dest = project_guide_dir / _mirrored_filename(doc.title, doc.file_url)
        if not await asyncio.to_thread(dest.exists):
            await mirror_document_to_nas(project_guide_dir, doc)
    counts["docs_imported"] += await import_new_files_from_nas(
        session, project_guide_dir, project_docs, project_id=project.id,
    )

    # Чаты, где с прошлой сверки ничего не писали, перечитывать не нужно
    since = project.folder_synced_at

    # Уровень проекта: его собственные фото и переписка — прямо в «Фото»/«Переписка»
    project_photo_dir = root / "Фото"
    photos_before = len(await _load_photos(session, None, project.id))
    project_photos = await export_photos(session, project_photo_dir, project_id=project.id)
    if len(project_photos) < photos_before:
        counts["photos_removed"] += photos_before - len(project_photos)
    counts["photos_imported"] += await import_new_photos_from_nas(
        session, project_photo_dir, project_photos, project_id=project.id,
    )
    await export_chats(session, root / "Переписка", project_id=project.id, since=since)

    # Уровень ШУ: у каждого шкафа — подпапка внутри «Фото», «Переписка», «_Маркировка»,
    # «_Руководство» (без отдельной папки-дубликата шаблона на ШУ, см. _ensure_cabinet_structure)
    for cabinet in await CabinetRepository(session).list_by_project(project.id):
        await _relocate_cabinet_structure(root, cabinet, session)
        await _ensure_cabinet_structure(root, cabinet)
        cabinet_name = _cabinet_folder_name(cabinet)

        cabinet_guide_dir = root / "_Руководство" / cabinet_name
        cabinet_docs, _ = await doc_repo.list_admin(cabinet_id=cabinet.id, limit=10_000)
        for doc in cabinet_docs:
            dest = cabinet_guide_dir / _mirrored_filename(doc.title, doc.file_url)
            if not await asyncio.to_thread(dest.exists):
                await mirror_document_to_nas(cabinet_guide_dir, doc)
        counts["docs_imported"] += await import_new_files_from_nas(
            session, cabinet_guide_dir, cabinet_docs, cabinet_id=cabinet.id,
        )

        cabinet_photo_dir = root / "Фото" / cabinet_name
        cab_photos_before = len(await _load_photos(session, cabinet.id, None))
        cabinet_photos = await export_photos(session, cabinet_photo_dir, cabinet_id=cabinet.id)
        if len(cabinet_photos) < cab_photos_before:
            counts["photos_removed"] += cab_photos_before - len(cabinet_photos)
        counts["photos_imported"] += await import_new_photos_from_nas(
            session, cabinet_photo_dir, cabinet_photos, cabinet_id=cabinet.id,
        )
        await export_chats(session, root / "Переписка" / cabinet_name, cabinet_id=cabinet.id, since=since)

    project.folder_synced_at = datetime.now(timezone.utc)
    await session.commit()

    if emit_events:
        from app.services.realtime_events import (
            publish_documents_changed,
            publish_photos_changed,
            publish_projects_changed,
        )
        await publish_projects_changed(project.id)
        if counts["docs_imported"]:
            await publish_documents_changed(project_id=project.id)
        if counts["photos_imported"] or counts["photos_removed"]:
            await publish_photos_changed(project_id=project.id)
    return counts


def _cabinet_folder_name(cabinet: Cabinet) -> str:
    """Папка ШУ внутри папки проекта: "29_099 ШУ-18К" либо просто номер объекта."""
    parts = [cabinet.object_number or f"ШУ-{cabinet.id}"]
    if cabinet.admin_internal_name:
        parts.append(cabinet.admin_internal_name)
    return sanitize_folder_name(" ".join(parts))


async def _relocate_cabinet_structure(root: Path, cabinet: Cabinet, session: AsyncSession) -> None:
    """Переносит подпапки ШУ (в _Маркировка/_Руководство/Фото/Переписка) на их
    актуальное имя при смене номера объекта или внутреннего названия ШУ.

    Без этого при смене названия просто заводилась бы новая пустая папка под
    новым именем (см. _ensure_cabinet_structure — она только создаёт, никогда
    не переименовывает), а все уже синхронизированные документы/фото ШУ
    оставались бы лежать под старым именем, никак не связанные с карточкой в
    приложении. cabinet.folder_name — то же самое отслеживание "как папка
    называется сейчас на самом деле", что и Project.folder_name у проектов."""
    new_name = _cabinet_folder_name(cabinet)
    old_name = cabinet.folder_name
    if old_name and old_name != new_name:
        for category in CABINET_CATEGORIES:
            old_path = root / category / old_name
            new_path = root / category / new_name
            if new_path == old_path or await asyncio.to_thread(new_path.exists):
                continue
            if not await asyncio.to_thread(old_path.is_dir):
                continue
            try:
                await asyncio.to_thread(new_path.parent.mkdir, parents=True, exist_ok=True)
                await asyncio.to_thread(old_path.rename, new_path)
                logger.info("Папка ШУ %s перенесена: %s → %s", cabinet.id, old_path, new_path)
            except OSError:
                logger.exception("Не удалось перенести папку ШУ %s из %s", cabinet.id, old_path)

    if cabinet.folder_name != new_name:
        cabinet.folder_name = new_name
        await session.commit()


async def _load_photos(
    session: AsyncSession, cabinet_id: int | None, project_id: int | None,
) -> list[CabinetPhoto]:
    from sqlalchemy import select

    stmt = select(CabinetPhoto).order_by(CabinetPhoto.sort_order, CabinetPhoto.id)
    stmt = stmt.where(
        CabinetPhoto.project_id == project_id if project_id is not None
        else CabinetPhoto.cabinet_id == cabinet_id
    )
    return list((await session.execute(stmt)).scalars().all())


async def _check_exported_photo(
    session: AsyncSession, photo: CabinetPhoto, dest_dir: Path, dest_dir_existed: bool,
) -> tuple[bool, bool]:
    """Сверка фото, которое уже выгружалось (nas_filename проставлен). Возвращает
    (оставить ли фото, изменилась ли запись)."""
    dest = dest_dir / photo.nas_filename
    if not await asyncio.to_thread(dest.exists):
        # Была ли папка на месте ДО этого прогона — критично для решения "файл
        # пропал = удалили вручную". Если папку только что создали мы сами
        # (relocate/переименование проекта не нашёл старую папку, NAS был
        # временно недоступен и т.п.), все "пропавшие" файлы в ней ложные, и
        # трогать фото в БД в этом прогоне нельзя.
        if not dest_dir_existed:
            logger.warning(
                "Фото %s: файл %s не найден, но подпапка «Фото» только что "
                "создана этим прогоном — не удаляю, похоже на проблему с "
                "переездом/доступностью папки, а не на реальное удаление",
                photo.id, dest,
            )
            return True, False
        await session.delete(photo)
        logger.info("Фото %s удалено вручную с NAS (%s) — убрано и в приложении", photo.id, dest)
        return False, True

    mtime = (await asyncio.to_thread(dest.stat)).st_mtime
    if photo.nas_mtime is None:
        # Первая сверка с этим полем в схеме — фиксируем базовую точку,
        # само по себе это не значит, что файл только что заменили
        photo.nas_mtime = mtime
        return True, True
    if mtime - photo.nas_mtime <= _MTIME_EPSILON_SECONDS:
        return True, False

    try:
        info = await asyncio.to_thread(save_local_file, dest)
    except OSError:
        logger.exception("Не удалось перезалить изменённое фото %s из %s", photo.id, dest)
        return True, False
    if not info.mime_type.startswith("image/"):
        logger.warning(
            "Файл %s заменён на не-изображение (%s) — фото %s не обновлено", dest, info.mime_type, photo.id,
        )
        return True, False
    photo.url = info.url
    photo.nas_mtime = mtime
    logger.info("Фото %s заменено на NAS (%s) — обновлено в приложении", photo.id, dest)
    return True, True


async def _export_new_photo(photo: CabinetPhoto, index: int, dest_dir: Path) -> bool:
    """Первая выгрузка фото в папку. Возвращает, изменилась ли запись."""
    src = UPLOAD_ROOT / (photo.url or "").removeprefix("/static/")
    if not await asyncio.to_thread(src.is_file):
        return False

    # Номер в начале удерживает порядок сортировки в проводнике
    stem = sanitize_folder_name(photo.caption) if photo.caption else f"Фото {index}"
    dest = dest_dir / f"{index:03d} {stem}{src.suffix}"
    if await asyncio.to_thread(dest.exists):
        # Файл с таким именем уже на месте — почти наверняка наша же прошлая
        # выгрузка, просто ещё не привязанная к записи (nas_filename пуст).
        # Привязываем, не перезаписывая содержимое.
        photo.nas_filename = dest.name
        photo.nas_mtime = (await asyncio.to_thread(dest.stat)).st_mtime
        return True
    try:
        await asyncio.to_thread(shutil.copyfile, src, dest)
        photo.nas_filename = dest.name
        photo.nas_mtime = (await asyncio.to_thread(dest.stat)).st_mtime
        return True
    except OSError:
        logger.exception("Не удалось скопировать фото %s в %s", photo.id, dest)
        return False


async def export_photos(
    session: AsyncSession, dest_dir: Path, *,
    cabinet_id: int | None = None, project_id: int | None = None,
) -> list[CabinetPhoto]:
    """Раскладывает фотографии в готовую папку «Фото» (её путь передаёт вызывающий
    код: сама «Фото» — для проекта, «Фото/{ШУ}» — для конкретного ШУ) и возвращает
    список оставшихся фото (без удалённых по ходу сверки) — вызывающий код передаёт
    его в import_new_photos_from_nas, чтобы не запрашивать те же строки из БД второй раз.

    Имя на NAS фото получает один раз (при первом экспорте) и дальше сверяется
    по нему (CabinetPhoto.nas_filename), а не пересчитывается из caption заново —
    иначе смена подписи в приложении плодила бы на диске второй файл вместо
    переиспользования старого. Смена подписи файл на диске не переименовывает.

    Файл, который уже был синхронизирован (nas_filename проставлен), а
    затем пропал с NAS — это осознанное удаление человеком, а не сбой: фото
    убирается и в приложении, а не восстанавливается копией из /uploads.

    Если файл на месте, но его содержимое подменили под тем же именем (mtime
    разошёлся с CabinetPhoto.nas_mtime) — новое содержимое перезаливается в
    /uploads, url обновляется. caption/sort_order при этом не трогаются, это
    поля приложения, а не диска."""
    photos = await _load_photos(session, cabinet_id, project_id)
    if not photos:
        return photos

    dest_dir_existed = await asyncio.to_thread(dest_dir.is_dir)
    await asyncio.to_thread(dest_dir.mkdir, parents=True, exist_ok=True)

    remaining: list[CabinetPhoto] = []
    changed = False
    for index, photo in enumerate(photos, start=1):
        if photo.nas_filename:
            keep, photo_changed = await _check_exported_photo(session, photo, dest_dir, dest_dir_existed)
        else:
            keep, photo_changed = True, await _export_new_photo(photo, index, dest_dir)
        changed = changed or photo_changed
        if keep:
            remaining.append(photo)

    if changed:
        await session.commit()
    return remaining


async def import_new_photos_from_nas(
    session: AsyncSession, dest_dir: Path, known_photos: list[CabinetPhoto], *,
    cabinet_id: int | None = None, project_id: int | None = None,
) -> int:
    """Обратное направление для фото — тот же принцип, что у import_new_files_from_nas,
    но область уже: только сама подпапка «Фото» конкретного ШУ/проекта (не весь
    корень, там фото и не раскладываются).

    Файлы, которые не похожи на изображение (mime не image/*), пропускает — в
    «Фото» иногда по ошибке кладут скан или документ, и заводить на него
    CabinetPhoto не нужно."""
    from app.repositories.document import PhotoRepository

    known_names = {p.nas_filename for p in known_photos if p.nas_filename}

    try:
        entries = await asyncio.to_thread(lambda: sorted(dest_dir.iterdir(), key=lambda p: p.name))
    except OSError:
        logger.exception("Не удалось прочитать папку «Фото» %s", dest_dir)
        return 0

    next_order = max((p.sort_order for p in known_photos), default=0) + 1
    photo_repo = PhotoRepository(session)
    imported = 0
    for entry in entries:
        if await asyncio.to_thread(entry.is_dir):
            continue
        if entry.name in known_names or entry.name.startswith("~$"):
            continue
        try:
            info = await asyncio.to_thread(save_local_file, entry)
        except OSError:
            logger.exception("Не удалось скопировать %s в uploads", entry)
            continue
        if not info.mime_type.startswith("image/"):
            continue

        await photo_repo.create(
            cabinet_id=cabinet_id,
            project_id=project_id,
            url=info.url,
            caption=entry.stem or None,
            sort_order=next_order,
            # Запоминаем имя как оно есть на диске — иначе следующая сверка
            # снова сочтёт файл новым (см. комментарий у CabinetPhoto.nas_filename)
            nas_filename=entry.name,
        )
        next_order += 1
        imported += 1
        logger.info("Подхвачено фото из папки «Фото» %s: %s", dest_dir, entry.name)

    if imported:
        await session.commit()
    return imported


def _format_message(msg, sender_name: str | None, attachments: list) -> str:
    stamp = msg.created_at.strftime("%d.%m.%Y %H:%M") if msg.created_at else "—"
    author = sender_name or "—"
    if msg.deleted_at:
        return f"[{stamp}] {author}: (сообщение удалено)"

    lines = [f"[{stamp}] {author}: {msg.text or ''}".rstrip()]
    for att in attachments:
        if att.attachment_type == "location":
            lines.append(f"    [геолокация: {att.latitude}, {att.longitude}]")
        else:
            lines.append(f"    [вложение: {att.file_name or 'без имени'}]")
    return "\n".join(lines)


async def _chat_transcript_target(session: AsyncSession, dest_dir: Path, chat) -> tuple[Path, str, str]:
    """(файл стенограммы, заголовок, имя владельца) — имя файла считается до
    чтения сообщений: по нему решаем, можно ли вообще пропустить чат."""
    from app.models.user import User

    owner = await session.get(User, chat.user_id)
    owner_name = (owner.full_name or owner.phone or f"id{chat.user_id}") if owner else f"id{chat.user_id}"
    title = _CHAT_TITLES.get(chat.chat_type, "Чат")
    if chat.chat_type == "service_request" and chat.service_request_id:
        title = f"Заявка {chat.service_request_id}"
    dest = dest_dir / f"{sanitize_folder_name(f'{title} — {owner_name}')}.txt"
    return dest, title, owner_name


async def _chat_messages(session: AsyncSession, chat_id: int) -> tuple[list, dict[int, list]]:
    """Сообщения чата с отправителями и их вложения по id сообщения."""
    from app.models.message import Message
    from app.models.message_attchment import MessageAttachment
    from app.models.user import User
    from sqlalchemy import select

    rows = (await session.execute(
        select(Message, User)
        .outerjoin(User, User.id == Message.sender_id)
        .where(Message.chat_id == chat_id)
        .order_by(Message.id)
    )).all()
    atts_by_msg: dict[int, list] = {m.id: [] for m, _ in rows}
    if rows:
        for att in (await session.execute(
            select(MessageAttachment).where(MessageAttachment.message_id.in_(atts_by_msg))
        )).scalars().all():
            atts_by_msg[att.message_id].append(att)
    return rows, atts_by_msg


async def _copy_chat_attachments(att_dir: Path, atts_by_msg: dict[int, list]) -> None:
    """Вложения кладём рядом со стенограммой, с id сообщения в имени — иначе
    одноимённые файлы из разных сообщений затирали бы друг друга. Копируются один
    раз: вложения неизменны."""
    for message_id, attachments in atts_by_msg.items():
        for att in attachments:
            if not att.file_url:
                continue
            src = UPLOAD_ROOT / att.file_url.removeprefix("/static/")
            if not await asyncio.to_thread(src.is_file):
                continue
            att_dest = att_dir / f"{message_id}_{sanitize_folder_name(att.file_name or src.name)}"
            if await asyncio.to_thread(att_dest.exists):
                continue
            await asyncio.to_thread(att_dir.mkdir, parents=True, exist_ok=True)
            try:
                await asyncio.to_thread(shutil.copyfile, src, att_dest)
            except OSError:
                logger.exception("Не удалось скопировать вложение %s", att.id)


async def export_chats(
    session: AsyncSession, dest_dir: Path, *,
    cabinet_id: int | None = None, project_id: int | None = None,
    since: datetime | None = None, only_chat_id: int | None = None,
) -> int:
    """Выгружает переписку в готовую папку «Переписка» (её путь передаёт вызывающий
    код: сама «Переписка» — для проекта, «Переписка/{ШУ}» — для конкретного ШУ):
    по файлу на чат, вложения — в подпапку «вложения» рядом.

    Стенограммы перезаписываются на каждой сверке: переписка растёт, и дописывать
    хвост было бы сложнее и ненадёжнее, чем просто собрать файл заново. Вложения
    наоборот копируются один раз — они неизменны.

    since — не перечитывать чаты, где с этого момента ничего не писали (обычно
    это folder_synced_at проекта). Файл всё равно собирается заново, если его
    ещё нет на диске: пропускать можно только то, что уже выгружено.

    only_chat_id — выгрузить один конкретный чат (закрытие заявки), не трогая
    соседние стенограммы."""
    from app.models.chat import Chat
    from sqlalchemy import select

    stmt = select(Chat).where(
        Chat.project_id == project_id if project_id is not None
        else Chat.cabinet_id == cabinet_id
    )
    if only_chat_id is not None:
        stmt = stmt.where(Chat.id == only_chat_id)
    chats = list((await session.execute(stmt)).scalars().all())
    if not chats:
        return 0

    att_dir = dest_dir / "вложения"
    await asyncio.to_thread(dest_dir.mkdir, parents=True, exist_ok=True)

    exported = 0
    for chat in chats:
        dest, title, owner_name = await _chat_transcript_target(session, dest_dir, chat)

        # Ничего не писали с прошлой сверки и файл уже есть — перечитывать
        # переписку незачем. На больших проектах это основная экономия.
        if (
            since is not None
            and chat.last_message_at is not None
            and chat.last_message_at <= since
            and await asyncio.to_thread(dest.exists)
        ):
            continue

        rows, atts_by_msg = await _chat_messages(session, chat.id)
        if not rows:
            continue

        header = [
            f"{title} — {owner_name}",
            f"Выгружено: {datetime.now(timezone.utc).strftime('%d.%m.%Y %H:%M')} UTC",
            "",
        ]
        body = [_format_message(m, u.full_name if u else None, atts_by_msg[m.id]) for m, u in rows]

        try:
            await asyncio.to_thread(dest.write_text, "\n".join(header + body), "utf-8")
            exported += 1
        except OSError:
            logger.exception("Не удалось записать стенограмму чата %s", chat.id)
            continue

        await _copy_chat_attachments(att_dir, atts_by_msg)
    return exported


async def import_new_files_from_nas(
    session: AsyncSession, dest_dir: Path, known_docs: list[Document], *,
    cabinet_id: int | None = None, project_id: int | None = None,
) -> int:
    """Обратное направление: файл положили в папку «_Руководство» напрямую —
    заводим на него документ в приложении. Возвращает число подхваченных файлов.

    Сканируется только сама папка «_Руководство» — своя для проекта (корень
    категории) и для каждого его ШУ (_Руководство/{ШУ}), её путь передаёт
    вызывающий код. Именно туда кладёт зеркалирование, и именно там человек
    оставляет файл «чтобы появился в приложении». Остальные подпапки шаблона
    (_Проект, _Программа, Фото и т.п.) не трогаем — файлы там разложены
    осмысленно вручную, и сваливать их в плоский список документов означало бы
    потерять эту структуру.

    Заводится как is_internal=True — файл попал в приложение в обход админской
    формы загрузки, где уровень доступа выбирают осознанно, поэтому по умолчанию
    он не должен быть виден вообще никому из пользователей, пока администратор
    вручную не откроет его через PATCH /admin/documents/{id} (см. Document.is_internal)."""
    if not settings.project_folders_root:
        return 0

    # Имя зеркала для документов, загруженных через приложение, плюс фактическое
    # имя для тех, что уже были подхвачены отсюда раньше
    known_names = {_mirrored_filename(d.title, d.file_url) for d in known_docs}
    known_names |= {d.nas_filename for d in known_docs if d.nas_filename}

    try:
        entries = await asyncio.to_thread(lambda: sorted(dest_dir.iterdir(), key=lambda p: p.name))
    except OSError:
        logger.exception("Не удалось прочитать папку «_Руководство» %s", dest_dir)
        return 0

    doc_repo = DocumentRepository(session)
    imported = 0
    for entry in entries:
        if await asyncio.to_thread(entry.is_dir):
            continue
        if entry.name in known_names or entry.name.startswith("~$"):
            continue
        try:
            info = await asyncio.to_thread(save_local_file, entry)
        except OSError:
            logger.exception("Не удалось скопировать %s в uploads", entry)
            continue

        await doc_repo.create(
            project_id=project_id,
            cabinet_id=cabinet_id,
            title=entry.stem or entry.name,
            doc_type=info.doc_type,
            file_url=info.url,
            file_size_bytes=info.file_size_bytes,
            mime_type=info.mime_type,
            requires_approval=False,
            is_internal=True,
            # Запоминаем имя как оно есть на диске — иначе следующая сверка
            # снова сочтёт файл новым (см. комментарий у Document.nas_filename)
            nas_filename=entry.name,
        )
        imported += 1
        logger.info(
            "Подхвачен файл из папки «_Руководство» %s: %s (заведён как is_internal=True, "
            "требует ручного открытия администратором)", dest_dir, entry.name,
        )

    if imported:
        await session.commit()
    return imported


async def _sync_all_projects(session: AsyncSession) -> dict:
    """Общий проход по всем активным проектам — переиспользуется и ночным cron'ом
    (sync_all_project_folders, своя сессия), и ручным запуском по кнопке
    (ProjectService.sync_all_folders_now, сессия запроса). Синхронизирует только
    проекты, у которых гарантия объекта ещё актуальна (+ неделя запаса) — см.
    is_sync_eligible; остальные только переезжают в свою годовую папку, без
    дорогой полной сверки.

    Раскладку по годам это ограничение не касается: папка проекта с истёкшей
    гарантией всё равно переезжает в свою годовую. Иначе половина архива навсегда
    осталась бы лежать плоско в корне — а именно старые проекты и составляют его
    основную часть.

    Одну "плохую" папку (например, недоступную по сети шару) не даёт уронить
    весь прогон — ошибка на проекте логируется и считается в failed, остальные
    проекты обрабатываются дальше."""
    project_repo = ProjectRepository(session)
    projects = await project_repo.list_all_active()
    stats = {"total": len(projects), "synced": 0, "relocated": 0, "failed": 0, "skipped": 0}
    total_docs_imported = 0
    total_photos_changed = 0
    for project in projects:
        # В create_only папки, заведённые людьми, не трогаем
        if not sync_allowed(project):
            stats["skipped"] += 1
            continue
        try:
            if is_sync_eligible(project):
                counts = await sync_project_folder(session, project, emit_events=False)
                total_docs_imported += counts["docs_imported"]
                total_photos_changed += counts["photos_imported"] + counts["photos_removed"]
                stats["synced"] += 1
            else:
                await relocate_project_folder(session, project)
                stats["relocated"] += 1
        except Exception:
            stats["failed"] += 1
            logger.exception("Не удалось синхронизировать папку проекта %s", project.id)

    # Массовая сверка публикует по одному агрегированному событию на затронутую
    # сущность, а не сотни событий в цикле.
    if stats["synced"] or stats["relocated"]:
        from app.services.realtime_events import (
            publish_documents_changed,
            publish_photos_changed,
            publish_projects_changed,
        )
        await publish_projects_changed(None)
        if total_docs_imported:
            await publish_documents_changed()
        if total_photos_changed:
            await publish_photos_changed()
    return stats


async def sync_all_project_folders() -> None:
    """Ночной прогон (см. _sync_all_projects) — своя сессия, без возврата статистики."""
    if not settings.project_folders_root:
        return
    async with AsyncSessionLocal() as session:
        await _sync_all_projects(session)


# --- fire-and-forget обёртки для вызова из request-хендлеров сервисов ---
# (своя сессия — вызываются после коммита основного запроса, не должны его блокировать/ронять)

def schedule_folder_creation(project_id: int) -> None:
    async def _task():
        async with AsyncSessionLocal() as session:
            project_repo = ProjectRepository(session)
            project = await project_repo.get_by_id(project_id)
            if project is None:
                return
            try:
                await create_project_folder_structure(project, project_repo)
            except Exception:
                logger.exception("Не удалось создать папку для проекта %s", project_id)
    spawn(_task())


def schedule_folder_sync(project_id: int) -> None:
    async def _task():
        async with AsyncSessionLocal() as session:
            project_repo = ProjectRepository(session)
            project = await project_repo.get_by_id(project_id)
            if project is None:
                return
            try:
                await sync_project_folder(session, project)
            except Exception:
                logger.exception("Не удалось синхронизировать папку проекта %s", project_id)
    spawn(_task())


def schedule_cabinet_folder(cabinet_id: int) -> None:
    """Подпапки ШУ разбросаны по проектным категориям (см. _ensure_cabinet_structure),
    единой папки-дубликата шаблона на ШУ нет.

    При смене номера объекта или внутреннего названия ШУ (в пределах того же
    проекта) существующие подпапки переименовываются на новое имя — см.
    _relocate_cabinet_structure, вызывается перед _ensure_cabinet_structure.

    При отвязке или переносе ШУ в другой проект старые подпапки НЕ переносятся и не
    удаляются: в них могут лежать файлы, положенные людьми вручную. Новые просто
    создаются на новом месте, старые при необходимости переносят руками — так же,
    как со сменой родителя у проекта."""
    async def _task():
        if not settings.project_folders_root:
            return
        async with AsyncSessionLocal() as session:
            cabinet = await CabinetRepository(session).get_by_id(cabinet_id)
            if cabinet is None or cabinet.project_id is None:
                return
            project = await ProjectRepository(session).get_by_id(cabinet.project_id)
            if project is None or not sync_allowed(project):
                return
            try:
                root = await _project_root_path(project, ProjectRepository(session))
                await _relocate_cabinet_structure(root, cabinet, session)
                await _ensure_cabinet_structure(root, cabinet)
            except Exception:
                logger.exception("Не удалось создать папку ШУ %s на NAS", cabinet_id)
    spawn(_task())


def schedule_request_chat_export(chat_id: int) -> None:
    """Выгружает стенограмму чата заявки в папку сразу при её закрытии.

    Закрытие — естественная точка архивации: чат становится read-only, значит
    выгруженный файл уже не устареет. Ждать ночной сверки незачем, а на самой
    сверке этот чат будет пропущен как неизменившийся."""
    async def _task():
        if not settings.project_folders_root:
            return
        async with AsyncSessionLocal() as session:
            from app.models.chat import Chat
            chat = await session.get(Chat, chat_id)
            if chat is None:
                return

            project_repo = ProjectRepository(session)
            cabinet = None
            if chat.cabinet_id is not None:
                cabinet = await CabinetRepository(session).get_by_id(chat.cabinet_id)
                project_id = cabinet.project_id if cabinet else None
            else:
                project_id = chat.project_id
            if project_id is None:
                return
            project = await project_repo.get_by_id(project_id)
            if project is None or not sync_allowed(project):
                return

            try:
                root = await _project_root_path(project, project_repo)
                dest_dir = root / "Переписка"
                if cabinet is not None:
                    dest_dir = dest_dir / _cabinet_folder_name(cabinet)
                await asyncio.to_thread(dest_dir.mkdir, parents=True, exist_ok=True)
                await export_chats(
                    session, dest_dir,
                    cabinet_id=chat.cabinet_id, project_id=chat.project_id,
                    only_chat_id=chat_id,
                )
            except Exception:
                logger.exception("Не удалось выгрузить стенограмму чата %s при закрытии заявки", chat_id)
    spawn(_task())


def schedule_document_mirror(document_id: int) -> None:
    """Зеркалит документ в «_Руководство» — корень категории для документов
    проекта в целом, «_Руководство/{ШУ}» для документов конкретного ШУ (см.
    Document.project_id/cabinet_id — ровно одно из двух)."""
    async def _task():
        if not settings.project_folders_root:
            return
        async with AsyncSessionLocal() as session:
            doc = await DocumentRepository(session).get_by_id(document_id)
            if doc is None:
                return
            project_repo = ProjectRepository(session)
            cabinet = None
            project = None
            if doc.project_id is not None:
                project = await project_repo.get_by_id(doc.project_id)
            elif doc.cabinet_id is not None:
                cabinet = await CabinetRepository(session).get_by_id(doc.cabinet_id)
                if cabinet is not None and cabinet.project_id is not None:
                    project = await project_repo.get_by_id(cabinet.project_id)
            if project is None or not sync_allowed(project):
                return
            try:
                root = await _project_root_path(project, project_repo)
                guide_dir = root / "_Руководство"
                if cabinet is not None:
                    guide_dir = guide_dir / _cabinet_folder_name(cabinet)
                await asyncio.to_thread(guide_dir.mkdir, parents=True, exist_ok=True)
                await mirror_document_to_nas(guide_dir, doc)
            except Exception:
                logger.exception("Не удалось зеркалить документ %s в «_Руководство» на NAS", document_id)
    spawn(_task())


def schedule_document_removal(
    *, cabinet_id: int | None, project_id: int | None, title: str, file_url: str | None,
) -> None:
    async def _task():
        if not settings.project_folders_root:
            return
        async with AsyncSessionLocal() as session:
            project_repo = ProjectRepository(session)
            project = None
            cabinet = None
            if project_id is not None:
                project = await project_repo.get_by_id(project_id)
            elif cabinet_id is not None:
                cabinet = await CabinetRepository(session).get_by_id(cabinet_id)
                if cabinet is not None and cabinet.project_id is not None:
                    project = await project_repo.get_by_id(cabinet.project_id)
            if project is None or not sync_allowed(project):
                return
            try:
                root = await _project_root_path(project, project_repo)
                guide_dir = root / "_Руководство"
                if cabinet is not None:
                    guide_dir = guide_dir / _cabinet_folder_name(cabinet)
                await remove_document_from_nas(guide_dir, title, file_url)
            except Exception:
                logger.exception(
                    "Не удалось убрать зеркало документа из «_Руководство» на NAS (cabinet_id=%s, project_id=%s)",
                    cabinet_id, project_id,
                )
    spawn(_task())


# Удаление фото через приложение убирает и его зеркало на NAS — иначе
# осиротевший файл на следующей сверке был бы подхвачен обратной
# синхронизацией заново как "новое" фото (import_new_photos_from_nas не
# видит, что оно уже было удалено, у него нет записи в БД, значит для него
# это неизвестный файл). nas_filename передаётся явно (не читается из БД
# заново) — вызывающий код уже удалил строку к этому моменту.
def schedule_photo_removal(
    *, cabinet_id: int | None, project_id: int | None, nas_filename: str | None,
) -> None:
    async def _task():
        if not settings.project_folders_root or not nas_filename:
            return
        async with AsyncSessionLocal() as session:
            project_repo = ProjectRepository(session)
            project = None
            cabinet = None
            if project_id is not None:
                project = await project_repo.get_by_id(project_id)
            elif cabinet_id is not None:
                cabinet = await CabinetRepository(session).get_by_id(cabinet_id)
                if cabinet is not None and cabinet.project_id is not None:
                    project = await project_repo.get_by_id(cabinet.project_id)
            if project is None or not sync_allowed(project):
                return
            try:
                root = await _project_root_path(project, project_repo)
                photo_dir = root / "Фото"
                if cabinet is not None:
                    photo_dir = photo_dir / _cabinet_folder_name(cabinet)
                dest = photo_dir / nas_filename
                if await asyncio.to_thread(dest.exists):
                    await asyncio.to_thread(dest.unlink)
            except Exception:
                logger.exception(
                    "Не удалось убрать зеркало фото из папки на NAS (cabinet_id=%s, project_id=%s)",
                    cabinet_id, project_id,
                )
    spawn(_task())
