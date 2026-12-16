import asyncio
import re
from datetime import datetime, timedelta, timezone
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, HTTPException, Path, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.constants import RoleName
from app.core.dependencies import get_role_from_token, get_session, require_role
from app.core.exceptions import NotFoundError
from app.models.bitrix_deal_sync_state import BitrixDealSyncState
from app.models.cabinet_register_state import CabinetRegisterState
from app.models.cabinets import Cabinet
from app.models.project import Project
from app.models.user import User
from app.repositories.project import ProjectRepository
from app.schemas.integrations import BitrixDealCheckOut, BitrixDealSearchOut, BitrixIntegrationOut, MqttDiagnosticOut
from app.services import bitrix_service
from app.services.bitrix_webhook_service import extract_production_number, upsert_project_from_deal


router = APIRouter(prefix="/admin/integrations", tags=["admin: integrations"])
DealId = Annotated[str, Path(pattern=r"^[1-9][0-9]{0,18}$")]
_DEAL_ID_RE = re.compile(r"[1-9][0-9]{0,18}")
_DEAL_SEARCH_LIMIT = 12


@router.get("/bitrix", response_model=BitrixIntegrationOut)
async def bitrix_status(
    _: User = Depends(require_role(RoleName.ADMIN)),
    session: AsyncSession = Depends(get_session),
):
    return BitrixIntegrationOut(
        webhook_configured=bool(settings.bitrix_webhook_url),
        project_key_configured=bool(settings.bitrix_project_code_key),
        last_run=await session.get(BitrixDealSyncState, 1),
    )


def _project_result(deal_id: str, project: Project, *, imported: bool = False) -> BitrixDealCheckOut:
    return BitrixDealCheckOut(
        status="archived" if project.deleted_at else "imported" if imported else "linked",
        deal_id=deal_id, project_id=project.id, title=project.name,
        production_number=project.production_number,
    )


async def _check_deal(
    session: AsyncSession, deal_id: str, *, actor: tuple[int, str] | None = None,
) -> BitrixDealCheckOut:
    existing = await ProjectRepository(session).find_by_bitrix_deal_id(deal_id)
    if existing is not None:
        return _project_result(deal_id, existing)
    await session.commit()

    if not settings.bitrix_webhook_url:
        raise HTTPException(503, "Входящий вебхук Bitrix не настроен")
    if actor is not None and not settings.bitrix_project_code_key:
        raise HTTPException(503, "Ключ формирования кодов проекта не настроен")

    try:
        deal = await bitrix_service.get_deal(deal_id)
    except ValueError:
        deal = None
    if not deal or str(deal.get("ID")) != deal_id:
        return BitrixDealCheckOut(status="unavailable", deal_id=deal_id)

    number = extract_production_number(deal)
    title = str(deal.get("TITLE") or "").strip() or None
    if not number:
        return BitrixDealCheckOut(status="unrecognized_number", deal_id=deal_id, title=title)
    if actor is None:
        return BitrixDealCheckOut(
            status="ready", deal_id=deal_id, title=title, production_number=number,
        )

    project, created = await upsert_project_from_deal(
        session, deal, missing_only=True, audit_actor=actor,
    )
    if project is None:
        raise HTTPException(503, "Не удалось сохранить проект из сделки")
    return _project_result(deal_id, project, imported=created)


@router.get("/bitrix/deals", response_model=list[BitrixDealSearchOut])
async def search_bitrix_deals(
    q: Annotated[str, Query(min_length=2, max_length=100)],
    _: User = Depends(require_role(RoleName.ADMIN)),
):
    term = q.strip()
    if len(term) < 2 or not any(character.isalnum() for character in term):
        raise HTTPException(422, "Введите название сделки или номер в производстве")
    if not settings.bitrix_webhook_url:
        raise HTTPException(503, "Входящий вебхук Bitrix не настроен")

    filters = [{"%TITLE": term}]
    production_field = settings.bitrix_field_production_number.strip()
    if production_field and re.fullmatch(r"[0-9]+(?:_[0-9]*)?", term):
        filters.insert(0, {f"%{production_field}": term})

    try:
        pages = await asyncio.gather(*(
            bitrix_service.list_deals(recent_first=True, filters=deal_filter)
            for deal_filter in filters
        ))
    except (httpx.RequestError, RuntimeError, ValueError):
        raise HTTPException(502, "Не удалось выполнить поиск сделок в Bitrix24") from None

    deals = {}
    for page, _ in pages:
        for deal in page:
            deal_id = str(deal["ID"])
            if _DEAL_ID_RE.fullmatch(deal_id):
                deals.setdefault(deal_id, deal)

    matches = list(deals.items())[:_DEAL_SEARCH_LIMIT]
    company_ids = {str(deal.get("COMPANY_ID") or "") for _, deal in matches}
    try:
        companies = await bitrix_service.get_company_names({
            company_id for company_id in company_ids if _DEAL_ID_RE.fullmatch(company_id)
        })
    except (httpx.RequestError, ValueError):
        companies = {}

    return [
        BitrixDealSearchOut(
            deal_id=deal_id,
            title=str(deal.get("TITLE") or "").strip() or None,
            production_number=extract_production_number(deal),
            company_name=companies.get(str(deal.get("COMPANY_ID") or "")),
        )
        for deal_id, deal in matches
    ]


@router.get("/bitrix/deals/{deal_id}", response_model=BitrixDealCheckOut)
async def check_bitrix_deal(
    deal_id: DealId,
    _: User = Depends(require_role(RoleName.ADMIN)),
    session: AsyncSession = Depends(get_session),
):
    return await _check_deal(session, deal_id)


@router.post("/bitrix/deals/{deal_id}/import", response_model=BitrixDealCheckOut)
async def import_bitrix_deal(
    deal_id: DealId,
    actor: User = Depends(require_role(RoleName.ADMIN)),
    actor_role: str = Depends(get_role_from_token),
    session: AsyncSession = Depends(get_session),
):
    return await _check_deal(session, deal_id, actor=(actor.id, actor_role))


@router.get("/mqtt/{cabinet_id}", response_model=MqttDiagnosticOut)
async def mqtt_status(
    cabinet_id: Annotated[int, Path(gt=0, le=2_147_483_647)],
    _: User = Depends(require_role(RoleName.ADMIN)),
    session: AsyncSession = Depends(get_session),
):
    cabinet = await session.get(Cabinet, cabinet_id)
    if cabinet is None or cabinet.deleted_at is not None:
        raise NotFoundError("ШУ не найден")
    last_register_at = await session.scalar(select(func.max(CabinetRegisterState.updated_at)).where(
        CabinetRegisterState.cabinet_id == cabinet_id,
    ))
    missing = [field for field, value in (
        ("host", cabinet.mqtt_host), ("port", cabinet.mqtt_port), ("topic", cabinet.mqtt_topic),
    ) if not value]
    stale_after = settings.telemetry_stale_seconds
    if missing:
        state = "not_configured"
    elif last_register_at is None:
        state = "no_data"
    elif last_register_at < datetime.now(timezone.utc) - timedelta(seconds=stale_after):
        state = "stale"
    else:
        state = "recent"
    return MqttDiagnosticOut(
        status=state, missing_fields=missing, last_register_at=last_register_at, stale_after_seconds=stale_after,
    )
