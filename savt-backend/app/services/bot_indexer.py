import asyncio
import logging
import subprocess
import tempfile
from collections.abc import Iterable
from pathlib import Path

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.background import spawn
from app.models.document import Document
from app.config import settings
from app.models.embedding import Embedding
from app.models.faq_entry import FaqEntry
from app.models.kbarticle import KbArticle
from app.models.kb_article_attachment import KbArticleAttachment
from app.services import indexing_status, yandex_service

logger = logging.getLogger(__name__)

UPLOAD_ROOT = Path("/code/uploads")
# Крупнее кусок — меньше их нужно, чтобы покрыть тот же объём текста, а
# значит вопросы-перечисления ("какие окна/роли есть") реже упираются в лимит
# количества кусков, отдаваемых модели за раз (см. _SCOPED_DOCS_LIMIT в
# bot_service.py).
CHUNK_SIZE = 1200
CHUNK_OVERLAP = 150



def _chunks(text: str) -> list[str]:
    text = text.strip()
    if not text:
        return []
    result = []
    start = 0
    while start < len(text):
        end = start + CHUNK_SIZE
        result.append(text[start:end])
        start += CHUNK_SIZE - CHUNK_OVERLAP
    return result



# Отсекаем совсем мелкие картинки (иконки, логотипы, декоративные элементы) —
# не тратим на них запросы к платным моделям, там всё равно нет полезного
# для поиска содержимого
_MIN_DOC_IMAGE_DIMENSION = 150
# Защита от неограниченных расходов на документ с кучей картинок — считается
# на весь документ, не на страницу
_MAX_DOC_IMAGES_ANALYZED = 15

_DOC_IMAGE_PROMPT = (
    "Это изображение со страницы технической документации на шкаф управления "
    "(схема, чертёж, фото компонента и т.п.). Опиши его для инженера: что "
    "изображено, какие обозначения/подписи видны, какая связь между "
    "элементами показана. Кратко и по делу, на русском языке."
)


def _doc_image_mime_type(img) -> str:
    fmt = (getattr(img.image, "format", None) or "PNG").lower() if img.image else "png"
    return f"image/{fmt}" if fmt in ("png", "jpeg", "webp") else "image/png"


def _doc_image_too_small(img) -> bool:
    if img.image is None:
        return False
    width, height = img.image.width, img.image.height
    return width < _MIN_DOC_IMAGE_DIMENSION and height < _MIN_DOC_IMAGE_DIMENSION


def _pdf_page_text_and_images(reader, page_num: int, want_images: bool) -> tuple[str, Iterable]:
    """Текст и картинки одной страницы. Нагружает процессор, поэтому вызывается через
    asyncio.to_thread: прямо в цикле событий большой PDF останавливал бы весь API."""
    page = reader.pages[page_num]
    text = (page.extract_text() or "").strip()
    images: Iterable = ()
    if want_images and (settings.bot_document_vision_enabled or not text):
        try:
            images = page.images
        except Exception:
            logger.warning("Не удалось получить изображения страницы %d PDF", page_num + 1)
    return text, images


async def _parse_pdf(path: Path) -> str:
    try:
        from pypdf import PdfReader
        reader = await asyncio.to_thread(PdfReader, str(path))
        page_count = await asyncio.to_thread(len, reader.pages)
    except Exception:
        logger.exception("Не удалось открыть PDF: %s", path)
        return ""

    parts: list[str] = []
    images_analyzed = 0
    for page_num in range(page_count):
        # Картинки достаются, только пока лимит анализа не исчерпан
        text, images = await asyncio.to_thread(
            _pdf_page_text_and_images, reader, page_num, images_analyzed < _MAX_DOC_IMAGES_ANALYZED,
        )
        if text:
            parts.append(text)

        image_iterator = iter(images)
        while images_analyzed < _MAX_DOC_IMAGES_ANALYZED:
            try:
                # pypdf декодирует картинку при обращении к итератору.
                img = await asyncio.to_thread(next, image_iterator, None)
            except Exception:
                logger.exception("Не удалось прочитать изображение на странице %d файла %s", page_num + 1, path)
                break
            if img is None:
                break
            if _doc_image_too_small(img):
                continue

            if not text:
                # Страница без текстового слоя — похоже на скан печатного
                # текста, OCR тут полезнее описания
                try:
                    ocr_text = await yandex_service.ocr_image(img.data)
                    if ocr_text.strip():
                        parts.append(ocr_text)
                except Exception:
                    logger.exception(
                        "OCR не удался для страницы %d файла %s", page_num + 1, path
                    )
            else:
                # Страница с текстом плюс картинка — обычно схема/фото рядом с
                # описанием, тут полезнее не OCR, а содержательное описание
                try:
                    description = await yandex_service.analyze_image(
                        img.data, _DOC_IMAGE_PROMPT, mime_type=_doc_image_mime_type(img),
                    )
                    if description.strip():
                        parts.append(f"[Изображение на стр. {page_num + 1}]: {description}")
                except Exception:
                    logger.exception(
                        "Анализ изображения не удался для страницы %d файла %s", page_num + 1, path
                    )

            images_analyzed += 1
            await asyncio.sleep(0.2)
    return "\n\n".join(parts)


def _docx_image_blobs(doc) -> list[tuple[bytes, str]]:
    """(байты, расширение) всех встроенных картинок документа — через
    relationships пакета .docx (doc.part.rels), не через обход XML вручную.
    Расширение берём из partname (реальное имя файла картинки внутри .docx,
    например "media/image5.emf") — по нему, а не по гаданию, понимаем, что
    Pillow не откроет и нужна конвертация через LibreOffice.

    В отличие от PDF, .docx не хранит разбивку по страницам на уровне файла
    (это только при печати/просмотре), поэтому "на какой странице" картинка —
    не определить."""
    blobs = []
    for rel in doc.part.rels.values():
        if "image" in rel.reltype:
            try:
                part = rel.target_part
                ext = Path(str(part.partname)).suffix.lstrip(".").lower() or "png"
                blobs.append((part.blob, ext))
            except Exception:
                continue
    return blobs


def _probe_image_bytes(data: bytes) -> tuple[int, int, str]:
    """(ширина, высота, mime_type) картинки по байтам. (0, 0, ...) — если PIL
    не смог открыть (например, EMF/WMF — Pillow их не читает вообще)."""
    try:
        from PIL import Image
        import io
        with Image.open(io.BytesIO(data)) as img:
            fmt = (img.format or "PNG").lower()
            mime = f"image/{fmt}" if fmt in ("png", "jpeg", "webp") else "image/png"
            return img.width, img.height, mime
    except Exception:
        return 0, 0, "image/png"


async def _convert_image_via_libreoffice(data: bytes, src_ext: str) -> bytes | None:
    """PIL-нечитаемый формат (EMF/WMF и т.п.) → PNG через LibreOffice, чтобы
    такие картинки не выпадали из анализа молча. Переиспользует тот же
    _convert_legacy_office, что и .doc/.xls — там только subprocess.run с
    другим --convert-to, ему всё равно, документ это или картинка."""
    tmp_path = Path(tempfile.mktemp(suffix=f".{src_ext}"))
    try:
        await asyncio.to_thread(tmp_path.write_bytes, data)
        return await _convert_legacy_office(tmp_path, "png")
    finally:
        await asyncio.to_thread(tmp_path.unlink, True)


def _iter_docx_block_items(doc):
    """Параграфы и таблицы в РЕАЛЬНОМ порядке документа — doc.paragraphs и
    doc.tables по отдельности этого не дают (это два независимых плоских
    списка), из-за чего вводный текст перед таблицей и сама таблица могли
    оказаться на разных концах извлечённого текста и разойтись по разным
    чанкам при разбивке. Стандартный приём для python-docx: обходим дочерние
    элементы doc.element.body напрямую, в порядке, как они там записаны."""
    from docx.oxml.table import CT_Tbl
    from docx.oxml.text.paragraph import CT_P
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    for child in doc.element.body.iterchildren():
        if isinstance(child, CT_P):
            yield Paragraph(child, doc)
        elif isinstance(child, CT_Tbl):
            yield Table(child, doc)


def _read_docx(path: Path) -> tuple[list[str], list[tuple[bytes, str]]]:
    """Текст документа по абзацам и строкам таблиц плюс встроенные картинки. Нагружает
    процессор, поэтому вызывается через asyncio.to_thread."""
    from docx import Document as DocxDocument
    from docx.table import Table

    doc = DocxDocument(str(path))
    parts = []
    for block in _iter_docx_block_items(doc):
        if isinstance(block, Table):
            for row in block.rows:
                row_text = " | ".join(cell.text for cell in row.cells)
                if row_text.strip():
                    parts.append(row_text)
        elif block.text.strip():
            parts.append(block.text)

    if not settings.bot_document_vision_enabled:
        return parts, []

    try:
        images = _docx_image_blobs(doc)
    except Exception:
        images = []
    return parts, images


async def _parse_docx(path: Path) -> str:
    try:
        parts, images = await asyncio.to_thread(_read_docx, path)
    except Exception:
        logger.exception("Не удалось разобрать Word-документ: %s", path)
        return ""

    analyzed = 0
    for data, ext in images:
        if analyzed >= _MAX_DOC_IMAGES_ANALYZED:
            break
        width, height, mime_type = await asyncio.to_thread(_probe_image_bytes, data)
        if width == 0 and height == 0:
            # Pillow не смог открыть — скорее всего EMF/WMF. Пробуем
            # сконвертировать в PNG через LibreOffice прежде, чем сдаться.
            converted = await _convert_image_via_libreoffice(data, ext)
            if converted is None:
                logger.warning(
                    "Картинка формата .%s в %s не читается ни Pillow, ни LibreOffice — пропущена", ext, path,
                )
                continue
            data = converted
            width, height, mime_type = await asyncio.to_thread(_probe_image_bytes, data)
            if width == 0 and height == 0:
                logger.warning("Картинка формата .%s в %s не открылась даже после конвертации", ext, path)
                continue
        if width < _MIN_DOC_IMAGE_DIMENSION and height < _MIN_DOC_IMAGE_DIMENSION:
            continue
        try:
            description = await yandex_service.analyze_image(data, _DOC_IMAGE_PROMPT, mime_type=mime_type)
            if description.strip():
                parts.append(f"[Изображение в документе]: {description}")
        except Exception:
            logger.exception("Анализ изображения не удался для %s", path)
        analyzed += 1
        await asyncio.sleep(0.2)

    return "\n".join(parts)


def _parse_excel(path: Path) -> str:
    try:
        import openpyxl
        wb = openpyxl.load_workbook(str(path), data_only=True, read_only=True)
        parts = []
        for sheet in wb.worksheets:
            for row in sheet.iter_rows(values_only=True):
                cells = [str(c) for c in row if c is not None]
                if cells:
                    parts.append(" | ".join(cells))
        return "\n".join(parts)
    except Exception:
        logger.exception("Не удалось разобрать Excel-файл: %s", path)
        return ""


async def _ocr_image_file(path: Path) -> str:
    try:
        return await yandex_service.ocr_image(await asyncio.to_thread(path.read_bytes))
    except Exception:
        logger.exception("OCR не удался для изображения: %s", path)
        return ""


_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}

# Старые бинарные форматы (Word/Excel 97-2003) python-docx/openpyxl не читают
# в принципе — это не тот же формат в другой обёртке, а совсем другой (OLE,
# не XML). Конвертируем через LibreOffice headless в современный .docx/.xlsx,
# а дальше уже переиспользуем обычный _parse_docx/_parse_excel как есть.
_LEGACY_OFFICE_TARGETS = {".doc": "docx", ".xls": "xlsx"}
_LIBREOFFICE_TIMEOUT_SECONDS = 90
# Коды выхода утилиты timeout: 124 — команда не уложилась во время, 137 — пришлось убивать (SIGKILL)
_TIMEOUT_EXIT_CODES = (124, 137)


def _run_libreoffice_convert(path: Path, target_ext: str, out_dir: str, profile_dir: str) -> bytes | None:
    """Синхронная часть (subprocess.run) — вызывается через asyncio.to_thread.
    -env:UserInstallation с отдельным профилем на каждый вызов — иначе
    параллельные конвертации (несколько документов проиндексированы почти
    одновременно) конфликтуют за один и тот же профиль LibreOffice и падают.

    Запускается через утилиту timeout: по истечении времени она убивает всё дерево
    процессов (soffice запускает дочерний soffice.bin, и после убийства одного лишь
    первого процесса тот продолжал бы работать и занимать память). Собственный
    timeout у subprocess.run убивает только первый процесс и здесь запасной предел."""
    try:
        result = subprocess.run(
            [
                "timeout", "--kill-after=5", str(_LIBREOFFICE_TIMEOUT_SECONDS),
                "soffice", "--headless", "--norestore",
                f"-env:UserInstallation=file://{profile_dir}",
                "--convert-to", target_ext, "--outdir", out_dir, str(path),
            ],
            capture_output=True, timeout=_LIBREOFFICE_TIMEOUT_SECONDS + 15,
        )
    except subprocess.TimeoutExpired:
        logger.warning("LibreOffice: превышено время конвертации %s", path)
        return None
    if result.returncode in _TIMEOUT_EXIT_CODES:
        logger.warning("LibreOffice: превышено время конвертации %s", path)
        return None
    if result.returncode != 0:
        logger.warning(
            "LibreOffice не смог сконвертировать %s: %s", path, result.stderr.decode(errors="replace")[:500],
        )
        return None
    converted = Path(out_dir) / f"{path.stem}.{target_ext}"
    if not converted.exists():
        logger.warning("LibreOffice не создал ожидаемый файл для %s", path)
        return None
    return converted.read_bytes()


async def _convert_legacy_office(path: Path, target_ext: str) -> bytes | None:
    with tempfile.TemporaryDirectory(prefix="office_convert_") as out_dir, \
         tempfile.TemporaryDirectory(prefix="lo_profile_") as profile_dir:
        try:
            return await asyncio.to_thread(_run_libreoffice_convert, path, target_ext, out_dir, profile_dir)
        except Exception:
            logger.exception("Не удалось сконвертировать %s через LibreOffice", path)
            return None


async def _extract_text(file_url: str) -> str:
    relative = file_url.removeprefix("/static/")
    path = UPLOAD_ROOT / relative
    if not await asyncio.to_thread(path.exists):
        logger.warning("Файл для индексации не найден на диске: %s", path)
        return ""

    suffix = path.suffix.lower()

    if suffix in _LEGACY_OFFICE_TARGETS:
        target_ext = _LEGACY_OFFICE_TARGETS[suffix]
        converted = await _convert_legacy_office(path, target_ext)
        if converted is None:
            logger.warning("Не удалось прочитать старый формат (%s) через LibreOffice: %s", suffix, path)
            return ""
        tmp_path = Path(tempfile.mktemp(suffix=f".{target_ext}"))
        try:
            await asyncio.to_thread(tmp_path.write_bytes, converted)
            if target_ext == "docx":
                return await _parse_docx(tmp_path)
            return await asyncio.to_thread(_parse_excel, tmp_path)
        finally:
            await asyncio.to_thread(tmp_path.unlink, True)

    if suffix == ".pdf":
        text = await _parse_pdf(path)
    elif suffix == ".docx":
        text = await _parse_docx(path)
    elif suffix == ".xlsx":
        text = await asyncio.to_thread(_parse_excel, path)
    elif suffix in _IMAGE_SUFFIXES:
        text = await _ocr_image_file(path)
    else:
        logger.info("Формат %s не поддерживается для извлечения текста: %s", suffix, path)
        return ""

    if not text.strip():
        logger.warning("Извлечённый текст пуст (файл без текстового слоя?): %s", path)
    return text



# Лимит Yandex — 10 запросов в секунду на весь аккаунт. Часть нужна боту (поиск и ответы в чатах),
# поэтому индексация берёт около 5 в секунду
_EMBED_PAUSE_SECONDS = 0.2
_KB_INDEX_LOCK_NAMESPACE = 7303
_INDEX_LOCK_NAMESPACES = {"kb_article": _KB_INDEX_LOCK_NAMESPACE, "faq": 7304, "document": 7305}


async def _release_connection(session: AsyncSession) -> None:
    """Завершает транзакцию чтения, и соединение возвращается в пул. Вызывается перед долгой
    работой (извлечение текста, запросы к Yandex), когда в сессии уже всё прочитано и ничего
    не записано: иначе соединение простаивало бы занятым минуты. Объекты остаются доступными
    (сессии создаются с expire_on_commit=False)."""
    await session.commit()


async def _upsert_chunks(
    session: AsyncSession,
    source_type: str,
    source_id: int,
    chunks: list[str],
    meta: dict,
) -> None:
    # Сначала все векторы, потом одна короткая запись. Пока считаются эмбеддинги (минуты для
    # большого файла), соединение с БД свободно, а старые записи не заблокированы и при сбое
    # Yandex остаются на месте
    await _release_connection(session)
    rows = [(chunk, meta) for chunk in chunks]
    vectors = await _embed_chunks(rows)
    await _lock_index_source(session, source_type, source_id)
    if source_type == "document" and not await session.scalar(
        select(Document.id).where(Document.id == source_id, Document.is_internal.is_(False))
    ):
        return
    await _replace_chunks(session, source_type, source_id, rows, vectors)


async def _embed_chunks(rows: list[tuple[str, dict]]) -> list[list[float]]:
    vectors = []
    for chunk, _ in rows:
        vectors.append(await yandex_service.embed_document(chunk))
        if settings.effective_embedding_provider != "local":
            await asyncio.sleep(_EMBED_PAUSE_SECONDS)
    return vectors


async def _replace_chunks(
    session: AsyncSession, source_type: str, source_id: int,
    rows: list[tuple[str, dict]], vectors: list[list[float]],
) -> None:
    await session.execute(
        delete(Embedding).where(
            Embedding.source_type == source_type,
            Embedding.source_id == source_id,
            Embedding.index_model == settings.knowledge_index,
        )
    )
    for i, ((chunk, meta), vector) in enumerate(zip(rows, vectors, strict=True)):
        session.add(Embedding(
            source_type=source_type,
            source_id=source_id,
            chunk_index=i,
            content=chunk,
            embedding=None if settings.effective_embedding_provider == "local" else vector,
            embedding_e5=vector if settings.effective_embedding_provider == "local" else None,
            index_model=settings.knowledge_index,
            meta=meta,
        ))
    await session.flush()


async def _lock_index_source(session: AsyncSession, source_type: str, source_id: int) -> None:
    await session.execute(select(func.pg_advisory_xact_lock(_INDEX_LOCK_NAMESPACES[source_type], source_id)))



async def index_faq_entry(session: AsyncSession, entry: FaqEntry) -> None:
    entry_id, question, answer = entry.id, entry.question, entry.answer
    text = f"Вопрос: {question}\nОтвет: {answer}"
    rows = [(chunk, {"title": question}) for chunk in _chunks(text)]
    await _release_connection(session)
    vectors = await _embed_chunks(rows)
    await _lock_index_source(session, "faq", entry_id)
    current = (await session.execute(
        select(FaqEntry.question, FaqEntry.answer).where(FaqEntry.id == entry_id)
    )).one_or_none()
    if current == (question, answer):
        await _replace_chunks(session, "faq", entry_id, rows, vectors)


async def index_kb_article(session: AsyncSession, article: KbArticle) -> None:
    article_id, title, content = article.id, article.title, article.content
    text = "\n\n".join(part for part in (title, content) if part and part.strip())
    body_meta = {"title": title, "kb_part": "body"}
    rows = [(chunk, body_meta) for chunk in _chunks(text)]

    attachment_stmt = select(KbArticleAttachment.id, KbArticleAttachment.file_url).where(
        KbArticleAttachment.article_id == article_id,
        KbArticleAttachment.requires_approval.is_(False),
    ).order_by(KbArticleAttachment.id)
    attachments = (await session.execute(attachment_stmt)).all()
    await _release_connection(session)
    for attachment_id, file_url in attachments:
        chunks = _chunks(await _extract_text(file_url))
        if not chunks:
            body_meta["extraction_failed"] = True
        meta = {"title": title, "kb_part": "attachment", "attachment_id": attachment_id, "file_url": file_url}
        rows.extend((chunk, meta) for chunk in chunks)

    vectors = await _embed_chunks(rows)
    # Пока извлекали текст, мог завершиться более новый прогон или измениться статья.
    await _lock_index_source(session, "kb_article", article_id)
    current = (await session.execute(
        select(KbArticle.title, KbArticle.content).where(KbArticle.id == article_id)
    )).one_or_none()
    if current != (title, content) or (await session.execute(attachment_stmt)).all() != attachments:
        return
    await _replace_chunks(session, "kb_article", article_id, rows, vectors)


async def index_document(session: AsyncSession, doc: Document) -> None:
    # Служебный документ (is_internal) не должен быть виден пользователю вообще —
    # значит, и в поиске бота его содержимое всплывать не должно. Чистим любые
    # уже существующие эмбеддинги (документ мог быть проиндексирован до того, как
    # его закрыли) и не создаём новые — это же убирает из поиска файлы,
    # подхваченные с NAS напрямую (см. import_new_files_from_nas), у них
    # is_internal=True с самого создания.
    if doc.is_internal:
        await _lock_index_source(session, "document", doc.id)
        if not await session.scalar(select(Document.is_internal).where(Document.id == doc.id)):
            return
        await session.execute(
            delete(Embedding).where(
                Embedding.source_type == "document",
                Embedding.source_id == doc.id,
            )
        )
        return
    await _release_connection(session)
    logger.info("Индексация документа id=%s, размер=%s байт", doc.id, doc.file_size_bytes)
    text = await _extract_text(doc.file_url)
    # Не удалось извлечь текст (нераспознанный формат, битый файл, документ без
    # текстового слоя и т.п.) — индексируем хотя бы заголовок, чтобы бот вообще
    # знал о существовании файла, но помечаем это в meta. Без этой пометки такой
    # документ навсегда застревал бы "уже проиндексированным" (у него ведь есть
    # embeddings) — reindex_all(force=False) больше никогда не пытался бы
    # переизвлечь текст повторно, даже после починки самого экстрактора.
    extraction_failed = not text.strip()
    if extraction_failed:
        text = doc.title or ""
    await _upsert_chunks(
        session, "document", doc.id, _chunks(text),
        {"title": doc.title, "cabinet_id": doc.cabinet_id, "file_url": doc.file_url,
         "extraction_failed": extraction_failed},
    )


def schedule_reindex_document(doc_id: int) -> None:
    """Фоновая (best-effort) переиндексация одного документа — после создания
    через форму загрузки или после смены is_internal через PATCH. Отдельная
    сессия — вызывается уже после commit основного запроса, не должна его
    блокировать/ронять."""
    key = (settings.knowledge_index, "document", doc_id)
    run = indexing_status.begin(key)

    async def _task():
        from app.database import AsyncSessionLocal
        try:
            with indexing_status.track(key, run):
                async with AsyncSessionLocal() as s:
                    doc = await s.get(Document, doc_id)
                    if doc:
                        await index_document(s, doc)
                        await s.commit()
                    run.status = "succeeded"
        except Exception:
            logger.exception("Фоновая переиндексация документа %s не удалась", doc_id)
    spawn(_task())


async def _resolve_project_document_scope(session: AsyncSession, project_id: int) -> tuple[set[int], set[int]]:
    """project_id + все его дочерние проекты (рекурсивно) → их ID и ID всех их
    ШУ — та же область, что видит бот в чате этого проекта (см.
    bot_service._resolve_project_scope, логика продублирована здесь, а не
    импортирована, чтобы не тянуть зависимость между индексатором и ботом)."""
    from app.models.cabinets import Cabinet as CabinetModel
    from app.models.project import Project as ProjectModel

    project_ids = {project_id}
    frontier = {project_id}
    while frontier:
        rows = (await session.execute(
            select(ProjectModel.id).where(
                ProjectModel.parent_project_id.in_(frontier), ProjectModel.deleted_at.is_(None),
            )
        )).scalars().all()
        new_ids = set(rows) - project_ids
        if not new_ids:
            break
        project_ids |= new_ids
        frontier = new_ids

    cabinet_rows = (await session.execute(
        select(CabinetModel.id).where(
            CabinetModel.project_id.in_(project_ids), CabinetModel.deleted_at.is_(None),
        )
    )).scalars().all()
    return project_ids, set(cabinet_rows)


async def _reindex_model(
    session: AsyncSession, model, source_type: str, index, already: set, stats: dict, label: str,
    scope_filter=None,
) -> None:
    """Индексирует все записи модели, кроме уже проиндексированных. Сначала
    читаются только id, а сама запись загружается внутри try: после rollback()
    после сбоя ранее прочитанные объекты протухают, и обращение к ним (даже к
    id) уронило бы весь прогон вместо одной записи."""
    stmt = select(model.id)
    if scope_filter is not None:
        stmt = stmt.where(scope_filter)
    for source_id in (await session.execute(stmt)).scalars().all():
        if (source_type, source_id) in already:
            stats["skipped"] += 1
            continue
        key = (settings.knowledge_index, source_type, source_id)
        run = indexing_status.begin(key)
        try:
            with indexing_status.track(key, run):
                source = await session.get(model, source_id)
                if source is None:
                    stats["skipped"] += 1
                else:
                    await index(session, source)
                    await session.commit()
                    stats[source_type] += 1
                run.status = "succeeded"
        except Exception:
            await session.rollback()
            stats["failed"] += 1
            logger.exception("Индексация %s %s не удалась", label, source_id)


async def reindex_all(
    session: AsyncSession, force: bool = False,
    scope: str = "all", project_id: int | None = None,
) -> dict:
    """Индексирует только ещё не проиндексированные записи.
    force=True — переиндексирует всё (старое поведение).

    scope — что индексировать: "all" (по умолчанию), "knowledge" (FAQ и КБ), "faq", "kb_article" или
    "document". project_id имеет смысл только вместе с scope="document" (или
    "all") — ограничивает документы этим проектом и его дочерними/ШУ, как и
    видит их бот в чате проекта; для FAQ/статей КБ (они не привязаны к
    проекту) параметр просто не используется.

    Каждый элемент коммитится отдельно и сам ловит свою ошибку: сбой на одном
    документе (например, сетевая ошибка Yandex API на одном из многих чанков
    большого файла) не откатывает уже проиндексированные FAQ/статьи/документы
    этого же прогона. Неудача попадает в stats["failed"] и не мешает остальным."""
    stats = {"faq": 0, "kb_article": 0, "document": 0, "skipped": 0, "failed": 0}

    if not force:
        kb_part = Embedding.meta["kb_part"].as_string()
        incomplete = or_(
            Embedding.meta["extraction_failed"].as_boolean().is_(True),
            and_(
                Embedding.source_type == "kb_article",
                or_(kb_part.is_(None), kb_part.not_in(("body", "attachment"))),
            ),
        )
        indexed = or_(Embedding.source_type != "kb_article", kb_part == "body")
        # PostgreSQL агрегирует метаданные по источнику. API получает только
        # пары тип/ID, а не JSON всех фрагментов индекса.
        statement = (
            select(Embedding.source_type, Embedding.source_id)
            .where(Embedding.index_model == settings.knowledge_index)
            .group_by(Embedding.source_type, Embedding.source_id)
            .having(func.bool_or(indexed), ~func.bool_or(incomplete))
        )
        scope_types = {"knowledge": ("faq", "kb_article"), "all": ("faq", "kb_article", "document")}
        statement = statement.where(Embedding.source_type.in_(scope_types.get(scope, (scope,))))
        already = set((await session.execute(statement)).tuples())
    else:
        already = set()

    if scope in ("all", "knowledge", "faq"):
        await _reindex_model(session, FaqEntry, "faq", index_faq_entry, already, stats, "FAQ")

    if scope in ("all", "knowledge", "kb_article"):
        await _reindex_model(session, KbArticle, "kb_article", index_kb_article, already, stats, "статьи КБ")

    if scope in ("all", "document"):
        scope_filter = None
        if project_id is not None:
            project_ids, cabinet_ids = await _resolve_project_document_scope(session, project_id)
            scope_filter = or_(Document.project_id.in_(project_ids), Document.cabinet_id.in_(cabinet_ids))
        await _reindex_model(
            session, Document, "document", index_document, already, stats, "документа", scope_filter,
        )

    return stats


_MODEL_BY_SOURCE_TYPE = {
    "faq": FaqEntry,
    "kb_article": KbArticle,
    "document": Document,
}


async def prune_orphaned(session: AsyncSession) -> dict:
    """Удаляет embeddings, чей источник (FAQ/статья КБ/документ) больше не
    существует. Основной сценарий — удаление категории каскадно сносит её
    статьи/вопросы на уровне БД (ondelete=CASCADE), в обход сервисного
    delete(), который обычно чистит embeddings сам."""
    stats = {"faq": 0, "kb_article": 0, "document": 0}

    rows = (await session.execute(
        select(Embedding.source_type, Embedding.source_id).distinct()
    )).all()
    ids_by_type: dict[str, set[int]] = {}
    for source_type, source_id in rows:
        ids_by_type.setdefault(source_type, set()).add(source_id)

    for source_type, ids in ids_by_type.items():
        model = _MODEL_BY_SOURCE_TYPE.get(source_type)
        if model is None:
            continue
        existing_ids = set((await session.execute(
            select(model.id).where(model.id.in_(ids))
        )).scalars().all())
        orphan_ids = ids - existing_ids
        if not orphan_ids:
            continue
        await session.execute(
            delete(Embedding).where(
                Embedding.source_type == source_type,
                Embedding.source_id.in_(orphan_ids),
            )
        )
        stats[source_type] = len(orphan_ids)
        logger.info("Удалено %d осиротевших embeddings типа %s", len(orphan_ids), source_type)

    await session.commit()
    return stats
