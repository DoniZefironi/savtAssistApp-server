#!/usr/bin/env python3
"""Пробный импорт ШУ для проектов 26_001–26_010."""

import argparse
from calendar import monthrange
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from getpass import getpass
import json
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener


BASE_URL = "http://127.0.0.1:8080/backend"
PROJECT_NUMBERS = tuple(f"26_{index:03d}" for index in range(1, 11))


@dataclass(frozen=True)
class ProjectSource:
    site: str
    warranty_terms: str
    invoice: str | None = None
    invoice_date: str | None = None
    warranty_months: int | None = None


@dataclass(frozen=True)
class Cabinet:
    number: str
    title: str
    kind: str
    model: str
    purpose: str
    reference: str

    @property
    def project_number(self):
        return self.number.split("-", 1)[0]

    def payload(self, project_id, source: ProjectSource):
        comment = f"{self.reference}. Объект — {source.site}. {source.warranty_terms}"
        payload = {
            "project_id": project_id,
            "object_number": self.number,
            "type": self.kind,
            "admin_internal_name": self.title,
            "description": f"{self.title}, САВТ {self.model}. {self.purpose}",
            "purpose": self.purpose,
        }
        if source.invoice_date is not None and source.warranty_months is not None:
            start = date.fromisoformat(source.invoice_date)
            end = add_months(start, source.warranty_months)
            payload.update(
                warranty_starts_at=f"{start}T00:00:00+00:00",
                warranty_ends_at=f"{end}T00:00:00+00:00",
            )
            comment += f" Даты в карточке рассчитаны по документу «{source.invoice}»."
        payload["admin_comment"] = comment
        return payload


PROJECT_SOURCES = {
    "26_001": ProjectSource(
        site="ПНС в Вейно, Могилевский район",
        warranty_terms="Гарантия по договору №2025-П-12/228 — 24 месяца с даты поставки.",
    ),
    "26_002": ProjectSource(
        site="Хирургический корпус №2 Минской областной клинической больницы, аг. Лесной, Минский район",
        warranty_terms="Гарантия по договору №2025-П-09/190 — 60 месяцев с ввода объекта в эксплуатацию.",
    ),
    "26_003": ProjectSource(
        site="ООО «Сервисный центр Веста». Адрес покупателя по счёту — Минская область, Дзержинский район, М-1, 319-й км, 6",
        warranty_terms="Гарантия по договору №2025-П-12/234 и паспортам — 24 месяца с поставки. В счёте №258 указан срок 4 месяца.",
        invoice="счёт-договор №258 от 15.12.2025",
        invoice_date="2025-12-15",
        warranty_months=24,
    ),
    "26_004": ProjectSource(
        site="Реконструкция системы водоснабжения в д. Бывальки, Лоевский район, Гомельская область",
        warranty_terms="Гарантия по паспортам — 12 месяцев с даты поставки.",
    ),
    "26_005": ProjectSource(
        site="Объект 952338 по спецификации №5, заказчик ООО «Лерандэм»",
        warranty_terms="Гарантия по паспорту и спецификации №5 — 24 месяца с даты поставки.",
    ),
    "26_006": ProjectSource(
        site="Реконструкция системы водоснабжения аг. Ломовичи, Октябрьский район, Гомельская область",
        warranty_terms="Гарантия по паспорту и счёту к договору №2025-П-12/238 — 12 месяцев с даты поставки.",
        invoice="счёт №1 к договору №2025-П-12/238 от 29.12.2025",
        invoice_date="2025-12-29",
        warranty_months=12,
    ),
    "26_007": ProjectSource(
        site="Строительство комплекса пограничной заставы в н. п. Сушитница, Малоритский район",
        warranty_terms="Гарантия по паспорту и спецификации №27 — 12 месяцев с даты поставки.",
    ),
    "26_008": ProjectSource(
        site="Жилой дом в районе ул. Кирова и пер. Минского, г. Могилев, 2-я очередь строительства",
        warranty_terms="Гарантия по паспорту и счёту — 12 месяцев с даты поставки.",
        invoice="счёт-договор №38 от 16.01.2026",
        invoice_date="2026-01-16",
        warranty_months=12,
    ),
    "26_009": ProjectSource(
        site="Городская клиническая больница, г. Гродно, пр. Янки Купалы, 94",
        warranty_terms="В проекте договора указана гарантия 24 месяца с ввода оборудования в эксплуатацию, до 30 месяцев с даты поставки.",
    ),
    "26_010": ProjectSource(
        site="КНС санатория «Лесные озёра», Витебская область, Ушачский район, Жарский с/с, 14, вблизи д. Вашково",
        warranty_terms="Гарантия по счёту — 12 месяцев с даты поставки.",
        invoice="счёт-договор №55 от 21.01.2026",
        invoice_date="2026-01-21",
        warranty_months=12,
    ),
}


PUMPS = "Управление насосами"
VENTILATION = "Вентиляция"
DISPATCH = "Диспетчеризация"
LIGHT = "Освещение"
VENTILATION_PURPOSE = "Управление системой вентиляции."


def from_passport(number, title, kind, model, purpose):
    serial = f"{model.split('-', 1)[0]}-20{number.replace('_', '.', 1)}"
    return Cabinet(number, title, kind, model, purpose, f"Паспорт {serial}")


# Суффиксы и количество сверены с упаковочными листами.
CABINETS = (
    Cabinet(
        "26_001", "СУГН", PUMPS, "1113-100-У3", "Управление группой насосов ПНС.",
        "Упаковочный лист 26_001. Модель указана по упаковочному листу",
    ),
    # 26_002-1 — рабочая станция РС-АСУ1, в импорт шкафов не входит.
    from_passport("26_002-2", "ЩАУ-В7", VENTILATION, "1103-016-У3", VENTILATION_PURPOSE),
    from_passport("26_002-3", "ЩАУ-В8", VENTILATION, "1103-016-У3", VENTILATION_PURPOSE),
    from_passport("26_002-4", "ЩА-Д0", DISPATCH, "1103-016-У3", "Диспетчеризация."),
    from_passport("26_002-5", "ЩА-Д1", DISPATCH, "0103-016-У3", "Диспетчеризация."),
    from_passport("26_002-6", "ЩА-Д2", DISPATCH, "0103-016-У3", "Диспетчеризация низковольтного оборудования ГРЩ."),
    from_passport("26_002-7", "ЩА-Д3", VENTILATION, "0103-016-У3", VENTILATION_PURPOSE),
    from_passport("26_002-8", "ЩА-Д4", LIGHT, "0103-016-У3", "Управление аварийным освещением."),
    from_passport("26_002-9.1", "ЩА-Д5", VENTILATION, "0103-016-У3", VENTILATION_PURPOSE),
    from_passport("26_002-9.2", "ЩА-Д9", VENTILATION, "0103-016-У3", VENTILATION_PURPOSE),
    from_passport("26_002-9.3", "ЩА-Д11", VENTILATION, "0103-016-У3", VENTILATION_PURPOSE),
    from_passport("26_002-10", "ЩА-Д6", LIGHT, "0103-016-У3", "Управление аварийным освещением."),
    from_passport("26_002-11", "ЩА-Д7", LIGHT, "0103-016-У3", "Управление аварийным освещением."),
    from_passport("26_002-12", "ЩА-Д8", VENTILATION, "0103-016-У3", VENTILATION_PURPOSE),
    from_passport("26_002-13", "ЩА-Д10", VENTILATION, "0103-016-У3", VENTILATION_PURPOSE),
    from_passport("26_002-14", "ЩА-Д12", VENTILATION, "0103-016-У3", VENTILATION_PURPOSE),
    from_passport("26_002-15", "ЩА-Д13", DISPATCH, "0103-016-У3", "Диспетчеризация."),
    from_passport("26_003-1", "ШУ КНС №1", PUMPS, "2101-050-У1", "Управление насосами КНС №1."),
    Cabinet(
        "26_003-2", "ШУ повысительных насосов ХВС", PUMPS, "2110-063-У3",
        "Управление повысительными насосами холодного водоснабжения.",
        "Паспорт 2110-2026.003-2. Модель и назначение по обложке и упаковочному листу",
    ),
    from_passport("26_004-1.1", "ШУ-НС1", PUMPS, "1113-025-У1", "Управление оборудованием артезианской скважины."),
    from_passport("26_004-1.2", "ШУ-НС2", PUMPS, "1113-025-У1", "Управление оборудованием артезианской скважины."),
    from_passport(
        "26_005", "АВР4.1", "Ввод и распределение питания", "1103-010-УХЛ1",
        "Распределение электроэнергии и защита цепей от перегрузок и короткого замыкания.",
    ),
    from_passport("26_006-1.1", "ШУ-НС1", PUMPS, "1113-025-У1", "Управление оборудованием артезианской скважины."),
    from_passport("26_006-1.2", "ШУ-НС2", PUMPS, "1113-025-У1", "Управление оборудованием артезианской скважины."),
    from_passport(
        "26_007", "ШУ-СО+ВРУ", "Водоподготовка", "1101-032-У3", "Управление станцией обезжелезивания.",
    ),
    from_passport(
        "26_008", "ШНОФ с блоком управления", "Наружное освещение", "2101-020-У1", "Управление наружной подсветкой.",
    ),
    from_passport("26_009-1", "ШАУС-АВ 0,55", VENTILATION, "2000-004-У3", "Управление вентиляторами."),
    from_passport("26_009-2", "ШАУС-АВ 4,0", VENTILATION, "2000-010-У3", "Управление вентиляторами."),
    from_passport("26_009-3.1", "Я5111-0074", VENTILATION, "2000-004-У3", "Управление вентилятором."),
    from_passport("26_009-3.2", "Я5111-0074", VENTILATION, "2000-004-У3", "Управление вентилятором."),
    from_passport("26_009-4.1", "ШСАУ-В1 (Б)", VENTILATION, "2000-004-У3", "Управление вентиляторами."),
    from_passport("26_009-4.2", "ШСАУ-В27 (Б)", VENTILATION, "2000-004-У3", "Управление вентиляторами."),
    from_passport("26_009-5.1", "ШСАУ-В3 (Б)", VENTILATION, "2000-004-У3", "Управление вентиляторами."),
    from_passport("26_009-5.2", "ШСАУ-В28 (Б)", VENTILATION, "2000-004-У3", "Управление вентиляторами."),
    from_passport("26_009-6", "ШСАУ-В7 (Б)", VENTILATION, "0103-006-У3", VENTILATION_PURPOSE),
    from_passport("26_009-7.1", "ШСАУ-В8 (Б)", VENTILATION, "0103-004-У3", VENTILATION_PURPOSE),
    from_passport("26_009-7.2", "ШСАУ-В9 (Б)", VENTILATION, "0103-004-У3", VENTILATION_PURPOSE),
    from_passport("26_009-8.1", "ШСАУ-В1 (А)", VENTILATION, "2000-004-У3", "Управление вентиляторами."),
    from_passport("26_009-8.2", "ШСАУ-В31 (А)", VENTILATION, "2000-004-У3", "Управление вентиляторами."),
    from_passport("26_009-9.1", "ШСАУ-В3 (А)", VENTILATION, "2000-004-У3", "Управление вентиляторами."),
    from_passport("26_009-9.2", "ШСАУ-В32 (А)", VENTILATION, "2000-004-У3", "Управление вентиляторами."),
    from_passport("26_010", "СУЗН-КН", PUMPS, "2113-100-У1", "Управление насосами КНС."),
)


def add_months(start, months):
    year, month = divmod(start.year * 12 + start.month - 1 + months, 12)
    month += 1
    return date(year, month, min(start.day, monthrange(year, month)[1]))


class APIError(RuntimeError):
    pass


class API:
    def __init__(self):
        self.opener = build_opener(ProxyHandler({}))
        self.token = None

    def request(self, method, path, body=None):
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        request = Request(BASE_URL + path, data=data, headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=60) as response:
                return json.load(response)
        except HTTPError as exc:
            try:
                detail = json.load(exc).get("detail", "")
            except (ValueError, AttributeError):
                detail = ""
            if not isinstance(detail, str):
                detail = "Сервер отклонил параметры запроса"
            raise APIError(f"{method} {path} — HTTP {exc.code}. {detail}") from None
        except (URLError, TimeoutError) as exc:
            raise APIError(f"{method} {path} — нет ответа от API ({exc})") from None

    def login(self, login, password):
        response = self.request("POST", "/auth/admin-login", {"login": login, "password": password})
        self.token = response["access_token"]

    def all_items(self, path, **params):
        page = 1
        while True:
            query = urlencode({**params, "page": page, "size": 100})
            result = self.request("GET", f"{path}?{query}")
            yield from result["items"]
            if page >= result["pages"]:
                break
            page += 1


def number_key(number):
    return (number or "").strip().replace("_", "-")


def build_plan(api, cabinets):
    grouped = defaultdict(list)
    for cabinet in cabinets:
        grouped[cabinet.project_number].append(cabinet)

    plan = []
    for number in PROJECT_NUMBERS:
        rows = grouped.get(number)
        if not rows:
            print(f"Пропуск {number} — в документах не найдено ШУ для импорта")
            continue
        projects = [
            item for item in api.all_items("/admin/projects", search=number)
            if item.get("production_number") == number
        ]
        if len(projects) != 1:
            print(f"Пропуск {number} — проектов с точным номером найдено {len(projects)}")
            continue

        project = projects[0]
        project_id = project["id"]
        existing = {
            item["id"]: item for item in api.all_items("/admin/cabinets", project_id=project_id)
        }
        existing.update({
            item["id"]: item for item in api.all_items("/admin/cabinets", search=number)
            if number_key(item["object_number"]).startswith(number_key(number))
        })
        for cabinet in rows:
            keys = {number_key(cabinet.number)}
            if cabinet.number == number:
                keys.add(f"{number_key(number)}-1")
            matches = [item for item in existing.values() if number_key(item["object_number"]) in keys]
            if matches:
                in_project = next((item for item in matches if item["project_id"] == project_id), None)
                if in_project is not None:
                    print(f"Уже есть {cabinet.number} — ШУ #{in_project['id']}")
                else:
                    ids = ", ".join(str(item["id"]) for item in matches)
                    print(f"Пропуск {cabinet.number} — тот же номер у ШУ #{ids} вне проекта #{project_id}")
                continue
            if len(rows) > 1 and any(
                item["project_id"] == project_id and number_key(item["object_number"]) == number_key(number)
                for item in existing.values()
            ):
                print(f"Пропуск {cabinet.number} — в проекте есть ШУ без суффикса")
                continue

            source = PROJECT_SOURCES[number]
            payload = cabinet.payload(project_id, source)
            plan.append(payload)
            print(f"К созданию {cabinet.number} — {cabinet.title}, проект #{project_id} «{project['name']}»")
            print(f"  {source.site}")
            if "warranty_starts_at" in payload:
                starts = payload["warranty_starts_at"][:10]
                ends = payload["warranty_ends_at"][:10]
                print(f"  Гарантия {starts} — {ends}. {source.invoice}")
            else:
                print(f"  {source.warranty_terms} Даты оставлены пустыми.")
    return plan


def run(login, apply):
    print(f"Проекты {PROJECT_NUMBERS[0]}–{PROJECT_NUMBERS[-1]}. ШУ по документам — {len(CABINETS)}.")
    api = API()
    api.login(login, getpass(f"Пароль администратора {login} > "))
    plan = build_plan(api, CABINETS)
    if not apply:
        print(f"К созданию {len(plan)} ШУ. Для записи запусти скрипт с --apply.")
        return 0

    created = 0
    for payload in plan:
        try:
            result = api.request("POST", "/admin/cabinets", payload)
        except APIError as exc:
            print(f"Импорт остановлен на {payload['object_number']}. Успешно создано {created}.")
            raise APIError(f"{exc}. Перед повтором запусти предпросмотр.") from None
        created += 1
        print(f"Создано ШУ #{result['id']} — {result['object_number']}")
    print(f"Всего создано {created} ШУ.")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--login", default="admin", help="логин администратора SAVT Assist")
    parser.add_argument("--apply", action="store_true", help="создать отсутствующие ШУ")
    args = parser.parse_args()
    try:
        if args.apply:
            from fcntl import LOCK_EX, LOCK_NB, flock

            with open(__file__, "rb") as lockfile:
                try:
                    flock(lockfile, LOCK_EX | LOCK_NB)
                except BlockingIOError:
                    raise APIError("Этот файл импорта уже выполняется в другом процессе.") from None
                return run(args.login, apply=True)
        return run(args.login, apply=False)
    except APIError as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
