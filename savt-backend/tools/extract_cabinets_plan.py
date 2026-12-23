#!/usr/bin/env python3
"""Read-only экстрактор ШУ из производственной папки (Z:\\-= Производство =-\\!2026) в JSON-план.

Ничего не изменяет, не создаёт и не удаляет в исходной папке --source-dir.
Для старых .doc без парного .docx/.pdf копирует файл во временную папку %TEMP%
и конвертирует копию через MS Word COM / LibreOffice, затем временный файл удаляет.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from urllib.parse import urlsplit

import docx
from pypdf import PdfReader


DEFAULT_SOURCE_DIR = r"Z:\-= Производство =-\!2026"
DRIVE_FOLDER_RE = re.compile(r"/drive/(?:u/[0-9]+/)?folders/([A-Za-z0-9_-]+)/?")
URL_RE = re.compile(r"https?://[^\s<>\"']+")
LEADING_NUM_RE = re.compile(r"^(\d{3})(?=[\sА-Яа-яA-Za-z_]|$)")

# Извлечение серийного номера вида 1113-2026.211, 0103-2026.218-2, 0103-2026.271-1.10, 1113-2026. 274-1
SERIAL_RE = re.compile(
    r"(?<!\d)(\d{4})\s*-\s*(20\d{2})\s*[.,]\s*(\d{3})(?:\s*[-_]\s*(\d+(?:\.\d+)?))?"
)
# Диапазон в имени паспорта: (1.1...1.22), (1.23...1.63), (1.1-1.10)
RANGE_RE = re.compile(r"\(\s*(\d+)\.(\d+)\s*(?:\.{2,3}|[-–—])\s*(\d+)\.(\d+)\s*\)")

# Ключевые слова для сопоставления к каноническим тегам cabinet_type из БД.
# Порядок важен: более узкие типы идут раньше общих.
TYPE_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("арм", ("арм ", "рабочее место", "урм-")),
    ("видеонаблюдение", ("видеонаблюден", "швн", "швуп")),
    ("дымоудаление", ("дымоудален", "подпор воздух", "пд1")),
    ("пожаротушение", ("пожаротушен", "пожарн")),
    ("наружное освещение", ("наружн", "шно", "шноф", "архитектурн", "подсветк", "горсвет", "уличн")),
    ("освещение", ("освещен", "аварийного освещ", "осветлен")),
    ("кнс", ("кнс", "канализацион", "сточных вод", "стоков")),
    ("управление скважинами", ("скважин", "артезиан", "суз", "шу-нс", "шунс")),
    ("водоподготовка", ("водоподготов", "обезжелезив", "шу-со", "водоочист", "фильтр", "коагулянт")),
    ("итп", ("итп", "тепловой пункт", "теплового пункта")),
    ("теплоснабжение", ("котельн", "шук", "отоплен", "гвс", "теплоснабж", "теплоносител", "горелк", "пропарк")),
    ("вентиляция", ("вентиляц", "вентилятор", "приточн", "вытяжн", "шув", "щау-в", "шсау-в", "шаус", "шау-в", "воздушно")),
    ("диспетчеризация", ("диспетчериз", "телемехан", "радиомодем", "шдкот", "щд", "шд", "ща-д", "шау-д", "тш", "телекоммуник")),
    ("управление насосами", ("насос", "пнс", "сугн", "сузн", "водоснабж", "хвс")),
    ("ввод и распределение питания", ("авр", "вру", "грщ", "аку", "компенсац", "реактивн", "щр", "шкаф питан", "шп", "швп", "абп", "бесперебойн", "распределен", "що70", "щит силов", "шс")),
    ("терморегулирование", ("термостат", "температур", "микроклимат", "птичник", "инкубат")),
    ("асу тп", ("асу тп", "асутп", "лини", "фасовк", "растаривател", "подающ", "обжиг", "станк", "стенд", "конвейер", "дозиров", "ску")),
)


@dataclass
class PassportData:
    source_path: Path
    model: str = ""
    serial: str = ""
    title: str = ""
    purpose: str = ""
    mounting: str = ""
    voltage: str = ""
    current: str = ""
    ip_rating: str = ""
    climate: str = ""
    dimensions: str = ""
    weight: str = ""
    warranty: str = ""
    components: list[str] = field(default_factory=list)
    range_spec: tuple[int, int, int] | None = None  # (group, start, end) e.g. (1, 1, 22)
    suffix: str | None = None
    warnings: list[str] = field(default_factory=list)


@dataclass
class PackingInfo:
    contract: str = ""
    buyer: str = ""
    ul_codes: list[str] = field(default_factory=list)
    total_qty: int = 0
    kit_notes: list[str] = field(default_factory=list)
    rows: list[tuple[str, str, int, str]] = field(default_factory=list)  # (contract_name, ul_code, qty, note)


def clean_ws(text: str) -> str:
    text = text.replace("\u00a0", " ").replace("\r", " ").replace("\n", " ")
    return re.sub(r"\s+", " ", text).strip()


def truncate(text: str | None, limit: int) -> str | None:
    if text is None:
        return None
    text = clean_ws(text)
    if not text:
        return None
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip(" ,;:-") + "…"


def canonical_drive_folder_url(raw: str) -> str | None:
    try:
        url = urlsplit(raw.strip().rstrip(".,;)"))
    except ValueError:
        return None
    if url.scheme != "https" or url.netloc.lower() != "drive.google.com":
        return None
    match = DRIVE_FOLDER_RE.fullmatch(url.path)
    if match is None:
        return None
    return f"https://drive.google.com/drive/folders/{match.group(1)}"


def leading_num(name: str) -> str | None:
    m = LEADING_NUM_RE.match(name)
    return m.group(1) if m else None


class DocConverter:
    """Конвертирует старые .doc во временные .docx в %TEMP% без изменения исходников."""

    def __init__(self) -> None:
        self._tmpdir = Path(tempfile.mkdtemp(prefix="savt_doc_ro_"))
        self._word = None
        self._counter = 0

    def _ensure_word(self):
        if self._word is not None:
            return self._word
        try:
            import win32com.client  # type: ignore
            word = win32com.client.DispatchEx("Word.Application")
            word.Visible = False
            word.DisplayAlerts = 0
            self._word = ("com", word)
            return self._word
        except Exception:
            pass
        # Fallback: PowerShell COM (работает без pywin32!)
        self._word = ("ps", None)
        return self._word

    def to_docx(self, src_doc: Path) -> Path | None:
        self._counter += 1
        tmp_doc = self._tmpdir / f"in_{self._counter}.doc"
        tmp_docx = self._tmpdir / f"out_{self._counter}.docx"
        shutil.copy2(src_doc, tmp_doc)
        mode, word = self._ensure_word()
        if mode == "com" and word is not None:
            try:
                doc = word.Documents.Open(str(tmp_doc), ReadOnly=True, AddToRecentFiles=False)
                try:
                    doc.SaveAs2(str(tmp_docx), FileFormat=16)  # wdFormatXMLDocument
                finally:
                    doc.Close(False)
                return tmp_docx if tmp_docx.is_file() else None
            except Exception:
                return None

        # PowerShell COM fallback (Windows)
        ps_script = (
            "$w = New-Object -ComObject Word.Application; "
            "$w.Visible = $false; $w.DisplayAlerts = 0; "
            "try { "
            f"$d = $w.Documents.Open('{str(tmp_doc)}', $false, $true); "
            f"$d.SaveAs([ref]'{str(tmp_docx)}', [ref]16); "
            "$d.Close([ref]$false); "
            "} finally { $w.Quit([ref]$false) }"
        )
        try:
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_script],
                capture_output=True, text=True, timeout=45,
            )
            if tmp_docx.is_file() and tmp_docx.stat().st_size > 0:
                return tmp_docx
        except Exception:
            pass
        return None

    def close(self) -> None:
        if self._word and self._word[0] == "com" and self._word[1] is not None:
            try:
                self._word[1].Quit(False)
            except Exception:
                pass
        shutil.rmtree(self._tmpdir, ignore_errors=True)


def find_marking_dirs(proj_dir: Path) -> list[Path]:
    dirs = [
        c for c in sorted(proj_dir.iterdir(), key=lambda p: p.name)
        if c.is_dir() and "маркир" in c.name.lower()
    ]
    return dirs


def collect_project_files(proj_dir: Path, proj_short: str) -> tuple[list[Path], list[Path], list[Path]]:
    """Собирает (паспорта, упаковочные листы, txt со ссылками) из папок маркировки (глубина до 2).

    Использует ограниченный обход (iterdir вместо rglob), чтобы не заходить в тяжёлые
    папки вроде Фото, _Проект, Программа, Coral, WAGO на сетевой шаре.
    """
    passports: list[Path] = []
    packings: list[Path] = []
    txts: list[Path] = []

    skip_dirs = ("coral", "сoral", "wago", "облак", "qr", "доукомплект", "фото", "photo", "программ", "проект", "чертеж")
    marking_dirs = find_marking_dirs(proj_dir)
    search_roots = marking_dirs if marking_dirs else [proj_dir]

    def _classify(path: Path) -> None:
        if path.name.startswith("~$"):
            return
        low = path.name.lower()
        ext = path.suffix.lower()
        if "паспорт" in low and ext in (".docx", ".pdf", ".doc"):
            passports.append(path)
        elif "упаковоч" in low and ext in (".docx", ".pdf", ".doc"):
            packings.append(path)
        elif ext == ".txt":
            txts.append(path)

    for root in search_roots:
        for child in sorted(root.iterdir(), key=lambda p: p.name):
            if child.is_file():
                _classify(child)
            elif child.is_dir():
                clow = child.name.lower()
                if any(skip in clow for skip in skip_dirs):
                    continue
                for sub in sorted(child.iterdir(), key=lambda p: p.name):
                    if sub.is_file():
                        _classify(sub)

    return passports, packings, txts


def parse_passport_filename(path: Path, proj_short: str) -> tuple[str | None, str | None, tuple[int, int, int] | None]:
    """Возвращает (серийный_ключ, суффикс, диапазон) из имени файла паспорта."""
    stem = path.stem
    rng = RANGE_RE.search(stem)
    range_spec = None
    if rng:
        g1, s1, g2, s2 = (int(rng.group(i)) for i in range(1, 5))
        if g1 == g2 and s2 >= s1:
            range_spec = (g1, s1, s2)

    m = SERIAL_RE.search(stem)
    if not m:
        return None, None, range_spec
    code4, year, num3, suffix = m.group(1), m.group(2), m.group(3), m.group(4)
    if num3 != proj_short:
        # Чужой номер проекта — всё равно вернём, но пометим
        pass
    if range_spec:
        key = f"{year}.{num3}({range_spec[0]}.{range_spec[1]}..{range_spec[0]}.{range_spec[2]})"
    else:
        key = f"{year}.{num3}" + (f"-{suffix}" if suffix else "")
    return key, suffix, range_spec


def deduplicate_passports(files: list[Path], proj_short: str) -> list[Path]:
    """Выбирает по одному лучшему файлу на каждый уникальный ШУ/диапазон."""
    # Отбрасываем обрезанные имена без номера проекта, если есть нормальные паспорта
    valid = []
    fallback = []
    for f in files:
        key, _, _ = parse_passport_filename(f, proj_short)
        if key:
            valid.append((key, f))
        else:
            fallback.append(f)

    if not valid:
        valid = [(f.stem.lower(), f) for f in fallback]

    grouped: dict[str, list[Path]] = defaultdict(list)
    for key, f in valid:
        grouped[key].append(f)

    def score(p: Path) -> tuple[int, int, int, float]:
        low = p.stem.lower()
        ext = p.suffix.lower()
        # .docx лучше для извлечения таблиц, затем .pdf, затем .doc
        ext_rank = {".docx": 3, ".pdf": 2, ".doc": 1}.get(ext, 0)
        # Черновые пометки штрафуем, если есть чистый файл
        is_draft = int(any(w in low for w in ("проверь", "чернов", "копия", "—", "размер", "спец", "спека", "вес")))
        # Версия _V1 / _V2 даёт бонус
        vm = re.search(r"_v(\d+)", low)
        ver = int(vm.group(1)) if vm else 0
        # Приоритет: чище файл (меньше is_draft), но если это _V2 — выше; потом расширение; потом mtime
        return (ver, -is_draft, ext_rank, p.stat().st_mtime)

    chosen: list[Path] = []
    for key in sorted(grouped.keys()):
        best = max(grouped[key], key=score)
        chosen.append(best)
    return chosen


def extract_qr_urls(txts: list[Path], proj_short: str) -> tuple[dict[str, str], str | None, list[str]]:
    """Разбирает 26_XXX.txt -> (карта по ключу позиции -> url, общий url если один, warnings)."""
    warnings: list[str] = []
    if not txts:
        return {}, None, warnings

    # Предпочитаем файл с точным номером проекта (26_224.txt), игнорируем чужие шаблоны (26_207.txt в 234)
    matching = [t for t in txts if proj_short in t.name]
    chosen = matching[0] if matching else txts[0]
    if not matching:
        warnings.append(f"QR txt файл назван не по проекту: {chosen.name}")

    raw = chosen.read_text(encoding="utf-8", errors="replace")
    by_key: dict[str, str] = {}
    all_urls: list[str] = []

    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        urls = URL_RE.findall(line)
        if not urls:
            continue
        canon = canonical_drive_folder_url(urls[0])
        if not canon:
            continue
        all_urls.append(canon)
        # Ищем префикс номера в начале строки: "1.", "1)", "2_", "5)", "26_224-1"
        m = re.match(r"^(?:26_\d{3}[-_.])?(\d+(?:\.\d+)?)\s*[\.\)_:-]", line)
        if m:
            by_key[m.group(1)] = canon

    unique_urls = list(dict.fromkeys(all_urls))
    shared_url = unique_urls[0] if len(unique_urls) == 1 else None
    return by_key, shared_url, warnings


def match_qr_url(
    suffix: str | None,
    by_key: dict[str, str],
    shared_url: str | None,
    index_1based: int,
) -> str | None:
    if shared_url:
        return shared_url
    if not by_key:
        return None
    if suffix:
        if suffix in by_key:
            return by_key[suffix]
        # Например, suffix="5.1" -> пробуем группу "5"
        group = suffix.split(".", 1)[0]
        if group in by_key:
            return by_key[group]
    if str(index_1based) in by_key:
        return by_key[str(index_1based)]
    return None


def parse_warranty_spec(raw: str | None) -> dict:
    """Разбирает строку гарантии из паспорта в структурированный срок для расчёта дат проекта."""
    text = clean_ws(raw or "")
    if not text:
        return {
            "basis": "unknown",
            "months_from_delivery": None,
            "months_from_commissioning": None,
            "cap_months_from_delivery": None,
            "raw": None,
        }

    # Убираем случайные разрывы внутри слов из PDF ("поста вки", "сдаты", "п ри")
    norm = re.sub(r"поста\s+вки", "поставки", text, flags=re.I)
    norm = re.sub(r"\bсдаты\b", "с даты", norm, flags=re.I)
    low = norm.lower()

    def _to_months(num_str: str, unit: str) -> int:
        val = int(num_str)
        return val * 12 if unit.lower().startswith(("год", "лет")) else val

    # Основной срок (первое число месяцев/лет)
    m_main = re.search(r"(\d+)\s*(?:\([^)]+\)\s*)?(месяц\w*|мес\.?|год\w*|лет)", norm, re.I)
    main_months = _to_months(m_main.group(1), m_main.group(2)) if m_main else None

    # Верхний предел «но не более M мес. с поставки / ТТН»
    m_cap = re.search(
        r"не\s+более\s*[–—-]?\s*(\d+)\s*(?:\([^)]+\)\s*)?(месяц\w*|мес\.?|год\w*|лет)",
        norm,
        re.I,
    )
    cap_months = _to_months(m_cap.group(1), m_cap.group(2)) if m_cap else None

    is_commissioning = any(k in low for k in ("ввода", "ввод", "акта", "сдачи-приемки", "сдачи-приёмки"))
    is_delivery = any(k in low for k in ("поставк", "отгрузк", "ттн", "накладн", "продаж"))

    if is_commissioning:
        return {
            "basis": "commissioning_with_cap" if cap_months else "commissioning",
            "months_from_delivery": None,
            "months_from_commissioning": main_months,
            "cap_months_from_delivery": cap_months,
            "raw": text,
        }
    if main_months and (is_delivery or len(low) <= 15):
        return {
            "basis": "delivery",
            "months_from_delivery": main_months,
            "months_from_commissioning": None,
            "cap_months_from_delivery": None,
            "raw": text,
        }
    return {
        "basis": "unknown",
        "months_from_delivery": None,
        "months_from_commissioning": None,
        "cap_months_from_delivery": cap_months,
        "raw": text,
    }


def _extract_common_from_lines(lines: list[str], data: PassportData) -> None:
    """Извлекает титульный лист, назначение и гарантию из плоских строк текста."""
    # Титульный лист — первые ~25 непустых строк до «Содержание»
    cover: list[str] = []
    for ln in lines[:40]:
        if re.match(r"^содержание\b", ln, re.I):
            break
        cover.append(ln)

    # Модель САВТ
    for ln in cover:
        m = re.search(r"САВТ\s+([0-9A-Za-zА-Яа-я.\-]+)", ln)
        if m and not data.model:
            cand = m.group(1).strip(" .,-")
            if re.search(r"\d{4}", cand):
                data.model = cand
                break

    # Серийный номер на титульнике (обычно после слова «Паспорт»)
    for idx, ln in enumerate(cover):
        if re.fullmatch(r"паспорт\.?", ln, re.I) and idx + 1 < len(cover):
            nxt = cover[idx + 1]
            m = SERIAL_RE.search(nxt)
            if m:
                code4, yr, num3, suf = m.group(1), m.group(2), m.group(3), m.group(4)
                data.serial = f"{code4}-{yr}.{num3}" + (f"-{suf}" if suf else "")
                break
    if not data.serial:
        for ln in cover:
            m = SERIAL_RE.search(ln)
            if m:
                code4, yr, num3, suf = m.group(1), m.group(2), m.group(3), m.group(4)
                data.serial = f"{code4}-{yr}.{num3}" + (f"-{suf}" if suf else "")
                break

    # Название шкафа на титульнике (между моделью САВТ и ТУ / Паспорт)
    title_parts: list[str] = []
    after_model = False
    for ln in cover:
        if re.search(r"САВТ\s+\d", ln):
            after_model = True
            continue
        if not after_model:
            continue
        if re.match(r"^(ТУ\s+BY|Паспорт\b|Могилев|г\.\s*Могилев)", ln, re.I):
            break
        if SERIAL_RE.search(ln):
            continue
        if ln and not re.fullmatch(r"[-–—\d\s]+", ln):
            title_parts.append(ln)
    if title_parts:
        data.title = clean_ws(" ".join(title_parts))

    full_text = "\n".join(lines)

    # 1. Назначение — ищем фразу «предназначен(а/о/ы) для ...» (пропускает оглавление)
    m_for = re.search(r"предназначен[аоы]?\s+для\s+([^\.\n]+(?:\n[^\.\n]+)?)", full_text, re.I)
    if m_for:
        p = clean_ws(m_for.group(1)).strip(" ;,.")
        if p:
            data.purpose = p[0].upper() + p[1:]
    else:
        # Берём последнее вхождение раздела «1. Назначение» (после оглавления)
        matches = list(re.finditer(
            r"1\.\s*Назначение\s*\n(.*?)(?:\n\s*2\.\s*Условия|\n\s*2\.\s*Технические|\Z)",
            full_text,
            re.I | re.S,
        ))
        if matches:
            body = clean_ws(matches[-1].group(1))
            if body:
                data.purpose = body.split(".", 1)[0].strip()

    # Гарантия из раздела 5 (чистый формат: «12 мес. с момента поставки»)
    m_war = re.search(
        r"гарантийный\s+срок\s+(?:эксплуатации|работы|службы)?[^\.]{0,220}",
        full_text,
        re.I,
    )
    if not m_war:
        # Иногда в разделе 5 нет слов «гарантийный срок», сразу «24 (двадцать четыре) месяца с даты...»
        m_sec5 = re.search(r"5\.\s*Ресурсы[^\n]*\n(.*?)(?:\n\s*6\.\s*Меры|\Z)", full_text, re.I | re.S)
        if m_sec5:
            m_war = re.search(
                r"\d+\s*(?:\([^)]+\)\s*)?(?:месяц\w*|мес\.?)\s+(?:с|от|со)\s+[^\.]{5,180}",
                m_sec5.group(1),
                re.I,
            )
    if m_war:
        s = clean_ws(m_war.group(0))
        s = re.split(r",?\s*п\s*ри\s+условии\b", s, maxsplit=1, flags=re.I)[0].strip(" .,;–-")
        m_mon = re.search(
            r"(\d+)\s*(?:\([^)]+\)\s*)?(месяц\w*|мес\.?|год\w*|лет)(.*)",
            s,
            re.I,
        )
        if m_mon:
            num_w, unit_w, tail = m_mon.group(1), m_mon.group(2).lower(), clean_ws(m_mon.group(3))
            short_unit = "мес." if unit_w.startswith("мес") else unit_w
            data.warranty = f"{num_w} {short_unit}" + (f" {tail}" if tail else "")
        else:
            data.warranty = s[:120]


def _summarize_components(rows: list[tuple[str, str, str, str]]) -> list[str]:
    """Формирует компактный список ключевых комплектующих из таблицы состава."""
    priority_kw = (
        "контроллер", "программируемое реле", "плк", "преобразователь частот", "пч",
        "устройство плавного пуска", "упп", "панель оператора", "hmi", "модем", "роутер",
        "коммутатор", "ибп", "блок питания", "реле безопасности", "регулятор", "трм",
        "терморегулятор", "контактор", "пускатель", "выключатель автоматический", "авт",
        "реле времени", "реле контроля", "реле промежуточное", "вентилятор", "термостат",
        "датчик", "преобразователь давления", "реле давления", "щит", "корпус", "шкаф",
    )
    scored: list[tuple[int, str]] = []
    seen: set[str] = set()
    for name, brand, model, qty in rows:
        name_c = clean_ws(name)
        brand_c = clean_ws(brand)
        model_c = clean_ws(model)
        qty_c = clean_ws(qty)
        if not name_c or name_c.lower() in ("наименование", "№", "п/п"):
            continue
        low = name_c.lower()
        prio = 99
        for idx, kw in enumerate(priority_kw):
            if kw in low:
                prio = idx
                break
        if prio == 99 and not model_c:
            continue
        # Короткая метка компонента
        short_name = name_c.split(",", 1)[0].split(";", 1)[0]
        if len(short_name) > 42:
            short_name = short_name[:40].rstrip() + "…"
        label_parts = [p for p in (brand_c, model_c) if p and p != "-"]
        label = " ".join(label_parts) if label_parts else short_name
        if brand_c and model_c and brand_c.lower() in model_c.lower():
            label = model_c
        # Добавляем короткий тип перед моделью для главных узлов
        if prio <= 14 and label_parts:
            prefix_map = {
                0: "ПЛК", 1: "ПР", 2: "ПЛК", 3: "ПЧ", 4: "ПЧ", 5: "УПП", 6: "УПП",
                7: "HMI", 8: "HMI", 9: "модем", 10: "роутер", 11: "коммутатор",
                12: "ИБП", 13: "БП", 14: "реле безоп.",
            }
            tag = prefix_map.get(prio)
            if tag and tag.lower() not in label.lower():
                label = f"{tag} {label}"
        qty_num = re.search(r"\d+", qty_c)
        if qty_num and int(qty_num.group(0)) > 1:
            entry = f"{qty_num.group(0)}×{label}"
        else:
            entry = label
        key = entry.lower()
        if key not in seen:
            seen.add(key)
            scored.append((prio, entry))

    scored.sort(key=lambda x: x[0])
    return [item for _, item in scored[:12]]


def parse_passport_docx(path: Path) -> PassportData:
    data = PassportData(source_path=path)
    doc = docx.Document(str(path))
    lines = [clean_ws(p.text) for p in doc.paragraphs if clean_ws(p.text)]
    _extract_common_from_lines(lines, data)

    comp_rows: list[tuple[str, str, str, str]] = []
    for table in doc.tables:
        if not table.rows:
            continue
        header = " ".join(clean_ws(c.text).lower() for c in table.rows[0].cells)
        if "наименование параметра" in header or (len(table.columns) == 2 and any(
            "заводской номер" in clean_ws(r.cells[0].text).lower() for r in table.rows
        )):
            for row in table.rows:
                if len(row.cells) < 2:
                    continue
                k = clean_ws(row.cells[0].text).lower()
                v = clean_ws(row.cells[1].text)
                if not v:
                    continue
                if "способу монтажа" in k:
                    data.mounting = v
                elif "напряжение питания" in k:
                    data.voltage = v
                elif "номинальный ток" in k:
                    data.current = v
                elif "степень защиты" in k:
                    data.ip_rating = v.replace("Р", "P").replace("І", "I")
                elif "группа исполнения" in k or "климатическ" in k:
                    data.climate = v
                elif "габаритные размеры" in k:
                    data.dimensions = v
                elif "масса" in k:
                    data.weight = v
                elif "заводской номер" in k:
                    m = SERIAL_RE.search(v)
                    if m:
                        code4, yr, num3, suf = m.group(1), m.group(2), m.group(3), m.group(4)
                        data.serial = f"{code4}-{yr}.{num3}" + (f"-{suf}" if suf else "")
        elif "производитель" in header or "модель" in header or len(table.columns) == 4:
            for row in table.rows[1:]:
                cells = [clean_ws(c.text) for c in row.cells[:4]]
                if len(cells) == 4:
                    comp_rows.append((cells[0], cells[1], cells[2], cells[3]))

    data.components = _summarize_components(comp_rows)
    return data


def parse_passport_pdf(path: Path) -> PassportData:
    data = PassportData(source_path=path)
    reader = PdfReader(str(path))
    lines: list[str] = []
    for page in reader.pages:
        text = page.extract_text() or ""
        for raw_ln in text.splitlines():
            ln = clean_ws(raw_ln)
            if ln and not re.fullmatch(r"-\s*\d+\s*-", ln):
                lines.append(ln)

    _extract_common_from_lines(lines, data)

    full = "\n".join(lines)
    # Извлечение технических характеристик из текста PDF
    patterns = (
        ("mounting", r"Исполнение по способу монтажа\s+([^\n]+)"),
        ("voltage", r"Номинальное напряжение питания,\s*В\s+([^\n]+)"),
        ("current", r"Номинальный ток потребления,\s*А\s+([^\n]+)"),
        ("ip_rating", r"Степень защиты оболочки[^\n]*?\s+(I[PР]\d{2})"),
        ("climate", r"Группа исполнения по ГОСТ[^\n]*?\s+([А-ЯA-Z]+\d(?:\.\d)?)"),
        ("dimensions", r"Габаритные размеры[^\n]*?мм\s+([0-9\sхx×*]+)"),
        ("weight", r"Масса,\s*кг,\s*не более\s+([0-9.,\s]+)"),
    )
    for attr, pat in patterns:
        m = re.search(pat, full, re.I)
        if m and not getattr(data, attr):
            val = clean_ws(m.group(1))
            if attr == "ip_rating":
                val = val.replace("Р", "P")
            setattr(data, attr, val)

    # Серийный номер из таблицы параметров
    m_ser = re.search(r"Заводской номер\s+([^\n]+)", full, re.I)
    if m_ser:
        ms = SERIAL_RE.search(m_ser.group(1))
        if ms:
            code4, yr, num3, suf = ms.group(1), ms.group(2), ms.group(3), ms.group(4)
            data.serial = f"{code4}-{yr}.{num3}" + (f"-{suf}" if suf else "")

    return data


def parse_packing_list(packings: list[Path], proj_short: str, converter: DocConverter) -> PackingInfo:
    info = PackingInfo()
    if not packings:
        return info

    # Берём упаковочные листы текущего проекта (игнорируем чужие вроде 26_254 в 270)
    matching = [p for p in packings if proj_short in p.name]
    targets = matching if matching else []
    if not targets:
        return info

    # Дедуплицируем по stem (.docx предпочтительнее .pdf)
    by_stem: dict[str, Path] = {}
    for p in targets:
        prev = by_stem.get(p.stem.lower())
        if prev is None or (p.suffix.lower() == ".docx" and prev.suffix.lower() != ".docx"):
            by_stem[p.stem.lower()] = p

    for path in sorted(by_stem.values(), key=lambda x: x.name):
        ext = path.suffix.lower()
        docx_path = path if ext == ".docx" else None
        if ext == ".doc":
            docx_path = converter.to_docx(path)

        if docx_path and docx_path.is_file():
            try:
                d = docx.Document(str(docx_path))
                for p in d.paragraphs:
                    t = clean_ws(p.text)
                    if not info.contract and re.match(r"^контракт поставки\s*:", t, re.I):
                        info.contract = re.sub(r"^контракт поставки\s*:\s*", "", t, flags=re.I).strip()
                    elif not info.buyer and re.match(r"^покупатель\s*:", t, re.I):
                        info.buyer = re.sub(r"^покупатель\s*:\s*", "", t, flags=re.I).strip()
                for tbl in d.tables:
                    if not tbl.rows or len(tbl.columns) < 6:
                        continue
                    hdr = " ".join(clean_ws(c.text).lower() for c in tbl.rows[0].cells)
                    if "обозначение" not in hdr:
                        continue
                    for row in tbl.rows[1:]:
                        cells = [clean_ws(c.text) for c in row.cells]
                        if len(cells) < 6:
                            continue
                        cname = cells[3]
                        ul = cells[4]
                        qty_m = re.search(r"\d+", cells[5])
                        qty = int(qty_m.group(0)) if qty_m else 0
                        note = cells[6] if len(cells) > 6 else ""
                        cname_low = cname.lower()
                        note_low = note.lower()
                        if "сопутствующ" in cname_low or note_low == "комплект":
                            kit_text = re.sub(r"^сопутствующая\s+комплектация\s*:\s*", "", cname, flags=re.I).strip()
                            if kit_text and kit_text not in info.kit_notes:
                                info.kit_notes.append(kit_text)
                            continue
                        if any(skip in cname_low for skip in ("паспорт", "руководство", "кабель", "датчик", "антенн")):
                            continue
                        if ul and "савт" in ul.lower():
                            info.ul_codes.append(ul)
                            info.total_qty += qty
                            info.rows.append((cname, ul, qty, note))
            except Exception:
                pass
        elif ext == ".pdf":
            try:
                reader = PdfReader(str(path))
                text = "\n".join((pg.extract_text() or "") for pg in reader.pages)
                if not info.contract:
                    m = re.search(r"Контракт поставки\s*:\s*([^\n]+)", text, re.I)
                    if m:
                        info.contract = clean_ws(m.group(1))
                if not info.buyer:
                    m = re.search(r"Покупатель\s*:\s*([^\n]+)", text, re.I)
                    if m:
                        info.buyer = clean_ws(m.group(1))
                for m in re.finditer(r"САВТ-20\d{2}\.\d{3}(?:-[\d.]+)?", text):
                    if m.group(0) not in info.ul_codes:
                        info.ul_codes.append(m.group(0))
            except Exception:
                pass

    return info


def infer_cabinet_type(title: str, purpose: str, project_name: str, components: list[str]) -> str:
    # Сначала смотрим в название и назначение ШУ, затем в название проекта
    primary = f"{title} {purpose}".lower()
    for tag, keywords in TYPE_RULES:
        if any(kw in primary for kw in keywords):
            return tag

    secondary = f"{project_name} {' '.join(components)}".lower()
    for tag, keywords in TYPE_RULES:
        if any(kw in secondary for kw in keywords):
            return tag

    return "асу тп"


def format_admin_internal_name(title: str, model: str, serial: str) -> str:
    base = clean_ws(title) or "Шкаф управления"
    # Не дублируем «САВТ ...» если уже есть в названии
    if model and serial:
        suffix = f"(САВТ {model} / {serial})"
    elif model:
        suffix = f"(САВТ {model})"
    elif serial:
        suffix = f"({serial})"
    else:
        suffix = ""
    if suffix and suffix.lower() not in base.lower():
        full = f"{base} {suffix}"
    else:
        full = base
    return truncate(full, 200) or "Шкаф управления"


def format_description(pdata: PassportData, ul_code: str | None, kit_notes: list[str] | None = None) -> str:
    parts: list[str] = []
    head_meta = []
    if pdata.model:
        head_meta.append(f"САВТ {pdata.model}")
    if pdata.serial:
        head_meta.append(f"зав. № {pdata.serial}")
    if ul_code:
        head_meta.append(f"УЛ {ul_code}")
    title = clean_ws(pdata.title) or "Шкаф управления"
    if head_meta:
        parts.append(f"{title} ({', '.join(head_meta)}).")
    else:
        parts.append(f"{title}.")

    tech: list[str] = []
    if pdata.mounting:
        m = pdata.mounting.strip().rstrip(".")
        tech.append(f"{m[0].upper() + m[1:]} исполнение" if "исполн" not in m.lower() else m[0].upper() + m[1:])
    if pdata.dimensions:
        dim = pdata.dimensions.replace("x", "×").replace("х", "×").replace("Х", "×")
        tech.append(f"{dim} мм" if "мм" not in dim.lower() else dim)
    if pdata.voltage:
        v = pdata.voltage
        tech.append(f"{v} В" if "в" not in v.lower() else v)
    if pdata.current:
        cur = pdata.current
        if re.fullmatch(r"[\d.,]+", cur):
            cur = f"до {cur} А"
        elif "а" not in cur.lower():
            cur = f"{cur} А"
        tech.append(cur)
    if pdata.ip_rating:
        tech.append(pdata.ip_rating)
    if pdata.climate:
        tech.append(pdata.climate)
    if pdata.weight:
        w = pdata.weight
        if re.fullmatch(r"[\d.,]+", w):
            w = f"до {w} кг"
        elif "кг" not in w.lower():
            w = f"{w} кг"
        tech.append(w)
    if tech:
        parts.append(", ".join(tech) + ".")

    if pdata.components:
        parts.append("Состав: " + ", ".join(pdata.components) + ".")

    if kit_notes:
        parts.append("Комплект: " + "; ".join(kit_notes) + ".")

    return truncate(" ".join(parts), 2000) or title


def format_admin_comment(packing: PackingInfo, pdata: PassportData) -> str | None:
    chunks: list[str] = []
    if packing.contract:
        chunks.append(packing.contract)
    if packing.buyer:
        chunks.append(f"Покупатель: {packing.buyer}")
    if pdata.warranty:
        chunks.append(f"Гарантия по паспорту: {pdata.warranty}")
    if not chunks:
        return None
    return truncate(" | ".join(chunks), 2000)


def build_cabinets_for_project(
    prod_number: str,
    project_name: str,
    proj_dir: Path,
    converter: DocConverter,
) -> tuple[list[dict], list[str]]:
    proj_short = prod_number.split("_", 1)[1]
    passports_raw, packings_raw, txts = collect_project_files(proj_dir, proj_short)
    warnings: list[str] = []

    if not passports_raw:
        return [], warnings

    passports = deduplicate_passports(passports_raw, proj_short)
    packing = parse_packing_list(packings_raw, proj_short, converter)
    qr_by_key, qr_shared, qr_warnings = extract_qr_urls(txts, proj_short)
    warnings.extend(qr_warnings)

    # Особый случай: например 26_220 имеет одновременно -1, -1.1 и -1.2 (если -1 дублирует -1.1/-1.2, помечаем warning)
    suffixes_found = [parse_passport_filename(p, proj_short)[1] for p in passports]
    for s in suffixes_found:
        if s and "." not in s and any(other and other.startswith(f"{s}.") for other in suffixes_found):
            warnings.append(f"Найдены и общий паспорт -{s}, и подномера -{s}.* — проверь, нет ли дубля")

    cabinets: list[dict] = []
    seen_object_numbers: set[str] = set()

    for idx, ppath in enumerate(passports, start=1):
        _, fn_suffix, range_spec = parse_passport_filename(ppath, proj_short)
        ext = ppath.suffix.lower()

        try:
            if ext == ".docx":
                pdata = parse_passport_docx(ppath)
            elif ext == ".pdf":
                pdata = parse_passport_pdf(ppath)
            elif ext == ".doc":
                converted = converter.to_docx(ppath)
                if converted is None:
                    warnings.append(f"Не удалось прочитать .doc паспорт: {ppath.name}")
                    pdata = PassportData(source_path=ppath)
                else:
                    pdata = parse_passport_docx(converted)
            else:
                pdata = PassportData(source_path=ppath)
        except Exception as exc:
            warnings.append(f"Ошибка разбора {ppath.name}: {exc}")
            pdata = PassportData(source_path=ppath)

        # Fallback серийного номера из имени файла
        m_fn = SERIAL_RE.search(ppath.stem)
        if not pdata.serial and m_fn:
            c4, yr, n3, suf = m_fn.group(1), m_fn.group(2), m_fn.group(3), m_fn.group(4)
            pdata.serial = f"{c4}-{yr}.{n3}" + (f"-{suf}" if suf else "")
        if not pdata.model and m_fn:
            pdata.model = m_fn.group(1)

        # Если паспорт на диапазон (например 26_218 (1.1...1.22)), разворачиваем поштучно
        if range_spec:
            grp, start_n, end_n = range_spec
            instances = [f"{grp}.{k}" for k in range(start_n, end_n + 1)]
        else:
            # Одиночный ШУ в проекте получает суффикс -1 по конвенции 26_201–26_210
            suf = fn_suffix
            if not suf:
                m_ser = SERIAL_RE.search(pdata.serial)
                suf = m_ser.group(4) if m_ser else None
            instances = [suf or "1"]

        # Определяем префикс кода модели (4 цифры) для серийников при развёртывании диапазона
        code4 = ""
        m_c = re.match(r"(\d{4})", pdata.serial or pdata.model or "")
        if m_c:
            code4 = m_c.group(1)

        cab_type = infer_cabinet_type(pdata.title, pdata.purpose, project_name, pdata.components)
        purpose = truncate(pdata.purpose or pdata.title, 200)
        admin_comment = format_admin_comment(packing, pdata)

        for inst_suf in instances:
            obj_num = f"{prod_number}-{inst_suf}"
            if obj_num in seen_object_numbers:
                warnings.append(f"Дубль номера ШУ {obj_num} ({ppath.name}) — пропущен")
                continue
            seen_object_numbers.add(obj_num)

            # Серийный номер конкретного экземпляра
            if range_spec and code4:
                inst_serial = f"{code4}-20{prod_number.replace('_', '.')}-{inst_suf}"
            else:
                inst_serial = pdata.serial

            inst_data = PassportData(
                source_path=pdata.source_path,
                model=pdata.model,
                serial=inst_serial,
                title=pdata.title,
                purpose=pdata.purpose,
                mounting=pdata.mounting,
                voltage=pdata.voltage,
                current=pdata.current,
                ip_rating=pdata.ip_rating,
                climate=pdata.climate,
                dimensions=pdata.dimensions,
                weight=pdata.weight,
                warranty=pdata.warranty,
                components=pdata.components,
            )

            # УЛ-код для данного экземпляра
            ul_code = f"САВТ-20{prod_number.replace('_', '.')}" + (f"-{inst_suf}" if len(passports) > 1 or range_spec else "")
            if packing.ul_codes:
                exact_ul = next((u for u in packing.ul_codes if u.endswith(f"-{inst_suf}")), None)
                if exact_ul:
                    ul_code = exact_ul
                elif len(packing.ul_codes) == 1 and len(passports) == 1 and not range_spec:
                    ul_code = packing.ul_codes[0]

            qr_url = match_qr_url(inst_suf, qr_by_key, qr_shared, idx)
            if not qr_url:
                warnings.append(f"Нет legacy_qr_url для {obj_num}")

            cabinets.append({
                "object_number": truncate(obj_num, 100),
                "type": truncate(cab_type, 100),
                "admin_internal_name": format_admin_internal_name(pdata.title, pdata.model, inst_serial),
                "description": format_description(inst_data, ul_code, packing.kit_notes if len(passports) == 1 else None),
                "purpose": purpose,
                "admin_comment": admin_comment,
                "legacy_qr_url": qr_url,
                "_source_passport": str(ppath.relative_to(proj_dir)),
            })

    if packing.total_qty and packing.total_qty != len(cabinets):
        warnings.append(
            f"Расхождение количества: по паспортам {len(cabinets)} ШУ, по упаковочному листу {packing.total_qty}"
        )

    return cabinets, warnings


def load_snapshot(snapshot_path: Path | None) -> tuple[dict[str, list[dict]], dict[int, list[dict]]]:
    if not snapshot_path or not snapshot_path.is_file():
        return {}, {}
    raw = json.loads(snapshot_path.read_text(encoding="utf-8"))
    by_num: dict[str, list[dict]] = defaultdict(list)
    for p in raw.get("projects", []):
        pn = p.get("production_number")
        if pn:
            by_num[pn].append(p)
    cabs_by_proj: dict[int, list[dict]] = defaultdict(list)
    for c in raw.get("cabinets", []):
        cabs_by_proj[c["project_id"]].append(c)
    return by_num, cabs_by_proj


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-dir", default=DEFAULT_SOURCE_DIR, help="исходная папка проектов (read-only)")
    parser.add_argument("--year", default="26", help="двузначный год (по умолч. 26)")
    parser.add_argument("--from-num", type=int, default=211, help="начальный номер проекта (включительно)")
    parser.add_argument("--to-num", type=int, default=284, help="конечный номер проекта (включительно)")
    parser.add_argument("--snapshot", default=None, help="опциональный db_snapshot.json для сверки project_id")
    parser.add_argument("--output", default="cabinets_plan_26_211_284.json", help="путь к выходному JSON-плану")
    args = parser.parse_args()

    source_root = Path(args.source_dir)
    if not source_root.is_dir():
        raise SystemExit(f"Исходная папка не найдена: {source_root}")

    snap_by_num, snap_cabs = load_snapshot(Path(args.snapshot) if args.snapshot else None)

    prod_dirs: dict[str, Path] = {}
    for entry in sorted(source_root.iterdir(), key=lambda p: p.name):
        if not entry.is_dir():
            continue
        n = leading_num(entry.name)
        if not n:
            continue
        key = f"{args.year}_{n}"
        is_copy = any(w in entry.name.lower() for w in ("копия", "copy"))
        if key not in prod_dirs or (not is_copy and any(w in prod_dirs[key].name.lower() for w in ("копия", "copy"))):
            prod_dirs[key] = entry

    converter = DocConverter()
    projects_out: list[dict] = []
    total_cabinets = 0
    total_warnings = 0

    try:
        for num in range(args.from_num, args.to_num + 1):
            pn = f"{args.year}_{num:03d}"
            pdir = prod_dirs.get(pn)

            db_matches = snap_by_num.get(pn, [])
            project_id = db_matches[0]["id"] if len(db_matches) == 1 else None
            project_name = db_matches[0]["name"] if len(db_matches) == 1 else (pdir.name if pdir else pn)
            existing_count = len(snap_cabs.get(project_id, [])) if project_id is not None else 0

            entry: dict = {
                "production_number": pn,
                "project_id": project_id,
                "project_name": project_name,
                "prod_folder": pdir.name if pdir else None,
                "existing_cabinets_in_snapshot": existing_count,
                "status": "no_prod_folder",
                "warnings": [],
                "cabinets": [],
            }

            if len(db_matches) > 1:
                entry["warnings"].append(
                    f"В snapshot найдено {len(db_matches)} проектов с номером {pn}: {[p['id'] for p in db_matches]}"
                )
            elif snap_by_num and len(db_matches) == 0:
                entry["warnings"].append(f"Проект {pn} не найден в db_snapshot.json по production_number")

            if pdir is None:
                projects_out.append(entry)
                total_warnings += len(entry["warnings"])
                continue

            cabs, warns = build_cabinets_for_project(pn, project_name, pdir, converter)
            entry["warnings"].extend(warns)
            entry["cabinets"] = cabs
            first_w = None
            for c in cabs:
                cm = re.search(r"Гарантия по паспорту:\s*(.+)", c.get("admin_comment") or "")
                if cm:
                    first_w = cm.group(1).strip()
                    break
            entry["warranty"] = parse_warranty_spec(first_w)
            if cabs:
                entry["status"] = "already_has_cabinets" if existing_count > 0 else "ready"
            else:
                entry["status"] = "no_passports"

            total_cabinets += len(cabs)
            total_warnings += len(entry["warnings"])
            projects_out.append(entry)
            print(
                f"{pn}: status={entry['status']:14s} cabs={len(cabs):2d} "
                f"warns={len(entry['warnings'])} | {pdir.name}",
                flush=True,
            )
    finally:
        converter.close()

    plan = {
        "meta": {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "source_dir": str(source_root),
            "year": args.year,
            "range": [args.from_num, args.to_num],
            "projects_total": len(projects_out),
            "projects_ready": sum(1 for p in projects_out if p["status"] == "ready"),
            "projects_no_passports": sum(1 for p in projects_out if p["status"] == "no_passports"),
            "cabinets_total": total_cabinets,
            "warnings_total": total_warnings,
        },
        "projects": projects_out,
    }

    out_path = Path(args.output)
    out_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    print("-" * 80)
    print(
        f"Готово: {out_path} | проектов ready={plan['meta']['projects_ready']}, "
        f"без паспортов={plan['meta']['projects_no_passports']}, "
        f"всего ШУ={total_cabinets}, предупреждений={total_warnings}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
