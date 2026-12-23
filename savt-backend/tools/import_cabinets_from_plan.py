#!/usr/bin/env python3
"""Кроссплатформенный импортёр ШУ из JSON-плана в SAVT Assist через HTTP API.

Работает на стандартной библиотеке Python 3.10+ (Windows и Linux).
По умолчанию запускается в режиме предпросмотра (dry-run) и ничего не меняет.
С флагом --apply создаёт отсутствующие ШУ (POST /admin/cabinets) и проставляет
legacy_qr_url (PATCH /admin/cabinets/{id}). Повторный запуск безопасен и
идемпотентен.
"""

from __future__ import annotations

import argparse
import calendar
from contextlib import contextmanager
from datetime import datetime
from getpass import getpass
import json
import os
from pathlib import Path
import re
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import ProxyHandler, Request, build_opener


DEFAULT_BASE_URL = "http://127.0.0.1:8080/backend"
DEFAULT_PLAN = Path(__file__).with_name("cabinets_plan_26_211_284.json")
DRIVE_FOLDER_RE = re.compile(r"/drive/(?:u/[0-9]+/)?folders/([A-Za-z0-9_-]+)/?")


class APIError(RuntimeError):
    pass


def canonical_drive_folder_url(raw: str | None) -> str | None:
    if not raw:
        return None
    try:
        url = urlsplit(raw.strip())
    except ValueError:
        return None
    if url.scheme != "https" or url.netloc.lower() != "drive.google.com":
        return None
    match = DRIVE_FOLDER_RE.fullmatch(url.path)
    if match is None:
        return None
    return f"https://drive.google.com/drive/folders/{match.group(1)}"


def number_key(number: str | None) -> str:
    return (number or "").strip().replace("_", "-")


def parse_only_filter(raw: str | None) -> set[str] | None:
    if not raw:
        return None
    result: set[str] = set()
    for token in raw.split(","):
        token = token.strip()
        if not token:
            continue
        m = re.fullmatch(r"(\d{2})_(\d{3})-(\d{2})_(\d{3})", token)
        if m and m.group(1) == m.group(3):
            yr = m.group(1)
            start, end = int(m.group(2)), int(m.group(4))
            for n in range(min(start, end), max(start, end) + 1):
                result.add(f"{yr}_{n:03d}")
            continue
        m2 = re.fullmatch(r"(\d{3})-(\d{3})", token)
        if m2:
            start, end = int(m2.group(1)), int(m2.group(2))
            for n in range(min(start, end), max(start, end) + 1):
                result.add(f"26_{n:03d}")
            continue
        if re.fullmatch(r"\d{3}", token):
            result.add(f"26_{token}")
        else:
            result.add(token)
    return result


class API:
    def __init__(self, base_url: str, timeout: int = 60) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.opener = build_opener(ProxyHandler({}))
        self.token: str | None = None

    def request(self, method: str, path: str, body: dict | None = None):
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read()
                if not raw:
                    return None
                return json.loads(raw.decode("utf-8"))
        except HTTPError as exc:
            try:
                detail = json.loads(exc.read().decode("utf-8")).get("detail", "")
            except Exception:
                detail = ""
            if not isinstance(detail, str):
                detail = json.dumps(detail, ensure_ascii=False)
            raise APIError(f"{method} {path} — HTTP {exc.code}. {detail}") from None
        except (URLError, TimeoutError, OSError) as exc:
            raise APIError(f"{method} {path} — нет ответа от API ({exc})") from None

    def login(self, login: str, password: str) -> None:
        resp = self.request("POST", "/auth/admin-login", {"login": login, "password": password})
        self.token = resp["access_token"]

    def all_items(self, path: str, **params):
        page = 1
        while True:
            query = urlencode({**params, "page": page, "size": 100})
            result = self.request("GET", f"{path}?{query}")
            yield from result["items"]
            if page >= result["pages"]:
                break
            page += 1


@contextmanager
def process_lock(lock_path: Path):
    """Защита от одновременного запуска двух --apply на Linux и Windows."""
    with open(lock_path, "rb") as fh:
        if os.name == "nt":
            import msvcrt
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise APIError("Импорт уже выполняется в другом процессе.") from None
            try:
                yield
            finally:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        else:
            import fcntl
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise APIError("Импорт уже выполняется в другом процессе.") from None
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)


def validate_plan(projects: list[dict], check_qr: bool) -> list[str]:
    errors: list[str] = []
    for proj in projects:
        pn = proj.get("production_number", "?")
        for idx, cab in enumerate(proj.get("cabinets", []), start=1):
            label = f"{pn}[#{idx} {cab.get('object_number')}]"
            obj = (cab.get("object_number") or "").strip()
            ctype = (cab.get("type") or "").strip()
            if not obj or len(obj) > 100:
                errors.append(f"{label}: некорректный object_number (1..100)")
            if not ctype or len(ctype) > 100:
                errors.append(f"{label}: некорректный type (1..100)")
            name = cab.get("admin_internal_name")
            if name is not None and (not str(name).strip() or len(str(name)) > 200):
                errors.append(f"{label}: admin_internal_name должен быть 1..200 символов (сейчас {len(str(name))})")
            purpose = cab.get("purpose")
            if purpose is not None and (not str(purpose).strip() or len(str(purpose)) > 200):
                errors.append(f"{label}: purpose должен быть 1..200 символов (сейчас {len(str(purpose))})")
            desc = cab.get("description")
            if desc is not None and len(str(desc)) > 2000:
                errors.append(f"{label}: description длиннее 2000 символов ({len(str(desc))})")
            comment = cab.get("admin_comment")
            if comment is not None and len(str(comment)) > 2000:
                errors.append(f"{label}: admin_comment длиннее 2000 символов ({len(str(comment))})")
            qr = cab.get("legacy_qr_url")
            if check_qr and qr:
                if len(str(qr)) > 200 or canonical_drive_folder_url(str(qr)) is None:
                    errors.append(f"{label}: невалидный legacy_qr_url: {qr!r}")
    return errors


def add_months(dt: datetime, months: int) -> datetime:
    total = dt.month - 1 + months
    year = dt.year + total // 12
    month = total % 12 + 1
    day = min(dt.day, calendar.monthrange(year, month)[1])
    return dt.replace(year=year, month=month, day=day)


def parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    return datetime.fromisoformat(s)


def resolve_warranty_months(entry: dict, mode: str) -> tuple[int | None, str]:
    """Возвращает (кол-во месяцев от shipment_actual_at, пояснение) по режиму."""
    if mode == "off":
        return None, "off"
    w = entry.get("warranty") or {}
    basis = w.get("basis") or "unknown"
    if basis == "delivery" and w.get("months_from_delivery"):
        return int(w["months_from_delivery"]), f"{w['months_from_delivery']} мес. от поставки"
    if mode == "cap" and basis == "commissioning_with_cap" and w.get("cap_months_from_delivery"):
        return int(w["cap_months_from_delivery"]), f"потолок {w['cap_months_from_delivery']} мес. от поставки"
    if basis in ("commissioning", "commissioning_with_cap"):
        return None, f"от ввода/акта ({w.get('raw') or basis})"
    return None, "нет срока гарантии в плане"


def build_actions(
    api: API,
    projects: list[dict],
    *,
    only: set[str] | None,
    use_legacy_qr: bool,
    warranty_mode: str,
    warranties_only: bool,
    overwrite_warranty: bool,
) -> tuple[list[dict], list[tuple[int, str, str]], list[dict], dict[str, int]]:
    to_create: list[dict] = []
    to_patch_qr: list[tuple[int, str, str]] = []  # (cabinet_id, object_number, legacy_qr_url)
    to_patch_warranty: list[dict] = []
    stats = {
        "projects_matched": 0,
        "projects_skipped": 0,
        "already_exists": 0,
        "warranty_already_set": 0,
        "warranty_skipped_unshipped": 0,
        "warranty_skipped_rule": 0,
    }

    for entry in projects:
        pn = entry.get("production_number", "")
        if only is not None and pn not in only:
            continue
        cabs = entry.get("cabinets") or []
        if not cabs and not entry.get("warranty"):
            stats["projects_skipped"] += 1
            continue

        api_projects = [
            item for item in api.all_items("/admin/projects", search=pn)
            if item.get("production_number") == pn
        ]
        target_project = None
        if len(api_projects) == 1:
            target_project = api_projects[0]
        elif len(api_projects) > 1:
            hinted_id = entry.get("project_id")
            target_project = next((p for p in api_projects if p["id"] == hinted_id), None)
            if target_project is None:
                print(
                    f"ПРОПУСК {pn} — найдено {len(api_projects)} проектов с таким номером "
                    f"({[p['id'] for p in api_projects]}), project_id не совпал"
                )
                stats["projects_skipped"] += 1
                continue
        else:
            print(f"ПРОПУСК {pn} — проект с точным номером не найден в API")
            stats["projects_skipped"] += 1
            continue

        project_id = target_project["id"]
        stats["projects_matched"] += 1

        # --- Гарантия проекта ---
        if warranty_mode != "off" and entry.get("warranty"):
            months, reason = resolve_warranty_months(entry, warranty_mode)
            if months is None:
                stats["warranty_skipped_rule"] += 1
                if warranties_only:
                    print(f"ГАРАНТИЯ ПРОПУСК {pn} (#{project_id}) — {reason}")
            else:
                has_existing_w = bool(target_project.get("warranty_ends_at"))
                if has_existing_w and not overwrite_warranty:
                    stats["warranty_already_set"] += 1
                    if warranties_only:
                        print(f"ГАРАНТИЯ УЖЕ ЕСТЬ {pn} (#{project_id}) — до {target_project['warranty_ends_at'][:10]}")
                else:
                    actual_dt = parse_iso_datetime(target_project.get("shipment_actual_at"))
                    if actual_dt is None:
                        stats["warranty_skipped_unshipped"] += 1
                        if warranties_only:
                            print(f"ГАРАНТИЯ ПРОПУСК {pn} (#{project_id}) — нет фактической отгрузки (shipment_actual_at=null)")
                    else:
                        end_dt = add_months(actual_dt, months)
                        to_patch_warranty.append({
                            "project_id": project_id,
                            "production_number": pn,
                            "warranty_starts_at": actual_dt.isoformat(),
                            "warranty_ends_at": end_dt.isoformat(),
                            "reason": reason,
                        })
                        print(
                            f"ГАРАНТИЯ К ЗАПИСИ {pn} (#{project_id}): "
                            f"{actual_dt.date().isoformat()} -> {end_dt.date().isoformat()} ({reason})"
                        )

        if warranties_only or not cabs:
            continue

        existing_in_project = {
            item["id"]: item for item in api.all_items("/admin/cabinets", project_id=project_id)
        }
        existing_all = dict(existing_in_project)
        for item in api.all_items("/admin/cabinets", search=pn):
            if number_key(item["object_number"]).startswith(number_key(pn)):
                existing_all[item["id"]] = item

        for cab in cabs:
            obj_num = cab["object_number"].strip()
            keys = {number_key(obj_num)}
            if obj_num == f"{pn}-1" and len(cabs) == 1:
                keys.add(number_key(pn))

            matches = [item for item in existing_all.values() if number_key(item["object_number"]) in keys]
            if matches:
                in_proj = next((m for m in matches if m["project_id"] == project_id), None)
                if in_proj is not None:
                    stats["already_exists"] += 1
                    qr_url = canonical_drive_folder_url(cab.get("legacy_qr_url")) if use_legacy_qr else None
                    if qr_url:
                        detail = api.request("GET", f"/admin/cabinets/{in_proj['id']}")
                        if not detail.get("legacy_qr_url"):
                            to_patch_qr.append((in_proj["id"], obj_num, qr_url))
                            print(f"ДОЗАПОЛНИТЬ QR {obj_num} (ШУ #{in_proj['id']}) -> {qr_url}")
                        else:
                            print(f"УЖЕ ЕСТЬ {obj_num} — ШУ #{in_proj['id']}")
                    else:
                        print(f"УЖЕ ЕСТЬ {obj_num} — ШУ #{in_proj['id']}")
                else:
                    ids = ", ".join(str(m["id"]) for m in matches)
                    print(f"ПРОПУСК {obj_num} — такой номер уже у ШУ #{ids} вне проекта #{project_id}")
                continue

            if len(cabs) > 1 and any(
                number_key(item["object_number"]) == number_key(pn)
                for item in existing_in_project.values()
            ):
                print(f"ПРОПУСК {obj_num} — в проекте #{project_id} уже есть ШУ без суффикса")
                continue

            payload = {
                "project_id": project_id,
                "object_number": obj_num,
                "type": cab["type"].strip(),
            }
            for opt_field in ("admin_internal_name", "description", "purpose", "admin_comment"):
                val = cab.get(opt_field)
                if val is not None and str(val).strip():
                    payload[opt_field] = str(val).strip()

            qr_url = canonical_drive_folder_url(cab.get("legacy_qr_url")) if use_legacy_qr else None
            to_create.append({
                "payload": payload,
                "legacy_qr_url": qr_url,
                "project_name": target_project["name"],
            })
            qr_note = " + legacy_qr" if qr_url else " (без QR)"
            print(
                f"К СОЗДАНИЮ {obj_num} [{payload['type']}] — "
                f"{payload.get('admin_internal_name', '')} | проект #{project_id}{qr_note}"
            )

    return to_create, to_patch_qr, to_patch_warranty, stats


def run(args: argparse.Namespace) -> int:
    plan_path = Path(args.plan)
    if not plan_path.is_file():
        raise APIError(f"Файл плана не найден: {plan_path}")

    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    projects = plan.get("projects") or []
    only = parse_only_filter(args.only)

    filtered_for_validation = [p for p in projects if only is None or p.get("production_number") in only]
    val_errors = validate_plan(filtered_for_validation, check_qr=not args.skip_legacy_qr)
    if val_errors:
        print("Ошибки валидации плана (исправьте перед запуском):", file=sys.stderr)
        for err in val_errors[:30]:
            print(f"  - {err}", file=sys.stderr)
        if len(val_errors) > 30:
            print(f"  ... и ещё {len(val_errors) - 30}", file=sys.stderr)
        return 2

    api = API(args.base_url, timeout=args.timeout)
    password = os.environ.get("SAVT_ADMIN_PASSWORD") or getpass(f"Пароль администратора {args.login} > ")
    api.login(args.login, password)

    to_create, to_patch_qr, to_patch_warranty, stats = build_actions(
        api,
        projects,
        only=only,
        use_legacy_qr=not args.skip_legacy_qr,
        warranty_mode=args.warranty_mode,
        warranties_only=args.warranties_only,
        overwrite_warranty=args.overwrite_warranty,
    )

    print("-" * 80)
    print(
        f"Итого по плану ({plan_path.name}): проектов сопоставлено={stats['projects_matched']}, "
        f"пропущено={stats['projects_skipped']}, уже есть ШУ={stats['already_exists']}, "
        f"к созданию ШУ={len(to_create)}, к дозаполнению legacy_qr={len(to_patch_qr)}, "
        f"к записи гарантии={len(to_patch_warranty)} "
        f"(уже задана={stats['warranty_already_set']}, без отгрузки={stats['warranty_skipped_unshipped']}, "
        f"по правилу/вводу={stats['warranty_skipped_rule']})."
    )

    if not args.apply:
        print("Режим предпросмотра (dry-run). Для записи запустите с флагом --apply.")
        return 0

    created = 0
    qr_patched = 0
    warranties_patched = 0
    for item in to_create:
        payload = item["payload"]
        try:
            result = api.request("POST", "/admin/cabinets", payload)
        except APIError as exc:
            print(f"ОСТАНОВКА на создании {payload['object_number']}. Создано={created}, QR={qr_patched}.")
            raise APIError(f"{exc}. Перед повтором запустите dry-run.") from None
        created += 1
        cab_id = result["id"]
        print(f"СОЗДАНО ШУ #{cab_id} — {result['object_number']}")

        qr_url = item["legacy_qr_url"]
        if qr_url:
            try:
                api.request("PATCH", f"/admin/cabinets/{cab_id}", {"legacy_qr_url": qr_url})
                qr_patched += 1
            except APIError as exc:
                print(f"ВНИМАНИЕ: ШУ #{cab_id} ({payload['object_number']}) создан, но PATCH legacy_qr_url не прошёл: {exc}")

    for cab_id, obj_num, qr_url in to_patch_qr:
        try:
            api.request("PATCH", f"/admin/cabinets/{cab_id}", {"legacy_qr_url": qr_url})
            qr_patched += 1
            print(f"ОБНОВЛЁН QR ШУ #{cab_id} ({obj_num})")
        except APIError as exc:
            print(f"ВНИМАНИЕ: PATCH legacy_qr_url для ШУ #{cab_id} ({obj_num}) не прошёл: {exc}")

    for witem in to_patch_warranty:
        pid = witem["project_id"]
        try:
            api.request("PATCH", f"/admin/projects/{pid}", {
                "warranty_starts_at": witem["warranty_starts_at"],
                "warranty_ends_at": witem["warranty_ends_at"],
            })
            warranties_patched += 1
            print(
                f"ГАРАНТИЯ ЗАПИСАНА {witem['production_number']} (#{pid}): "
                f"{witem['warranty_starts_at'][:10]} -> {witem['warranty_ends_at'][:10]}"
            )
        except APIError as exc:
            print(f"ВНИМАНИЕ: PATCH гарантии проекта {witem['production_number']} (#{pid}) не прошёл: {exc}")

    print("-" * 80)
    print(f"Готово: создано ШУ={created}, записано legacy_qr_url={qr_patched}, записано гарантий проектов={warranties_patched}.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", nargs="?", default=str(DEFAULT_PLAN), help="путь к JSON-плану от extract_cabinets_plan.py")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="базовый URL API (по умолч. http://127.0.0.1:8080/backend)")
    parser.add_argument("--login", default="admin", help="логин администратора SAVT Assist")
    parser.add_argument("--only", default=None, help="фильтр проектов: 26_211,26_212 или 26_211-26_220")
    parser.add_argument("--skip-legacy-qr", action="store_true", help="не отправлять PATCH legacy_qr_url")
    parser.add_argument(
        "--warranty-mode",
        choices=("delivery", "cap", "off"),
        default="delivery",
        help="delivery (по умолч.) — только от даты поставки; cap — также потолок «не более M мес. с поставки»; off — не трогать",
    )
    parser.add_argument("--warranties-only", action="store_true", help="обновить только гарантии проектов (без проверки/создания ШУ)")
    parser.add_argument("--overwrite-warranty", action="store_true", help="перезаписывать уже заполненные даты гарантии проекта")
    parser.add_argument("--timeout", type=int, default=60, help="таймаут HTTP-запросов в секундах")
    parser.add_argument("--apply", action="store_true", help="записать изменения в БД (без флага — только dry-run)")
    args = parser.parse_args()

    try:
        if args.apply:
            with process_lock(Path(__file__)):
                return run(args)
        return run(args)
    except APIError as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
