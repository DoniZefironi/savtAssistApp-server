import logging

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, status

from app.services.bitrix_webhook_service import (
    handle_deal_event,
    handle_reclamation_delete_webhook,
    handle_reclamation_webhook,
    handle_task_comment_webhook,
    handle_task_update_webhook,
    verify_token,
)

router = APIRouter(prefix="/webhooks/bitrix", tags=["bitrix webhooks"])
logger = logging.getLogger(__name__)


# Исходящий вебхук Bitrix24 на событие ONTASKCOMMENTADD — настраивается в самом
# Bitrix (обработчик события + application_token — добавить в bitrix_incoming_webhook_tokens)
@router.post("/task-comment", status_code=status.HTTP_204_NO_CONTENT)
async def task_comment_webhook(request: Request, background_tasks: BackgroundTasks):
    form = dict(await request.form())
    if not verify_token(form):
        raise HTTPException(status_code=403, detail="Invalid application_token")
    background_tasks.add_task(handle_task_comment_webhook, form)


# Исходящий вебхук Bitrix24 на событие ONTASKUPDATE — мгновенная синхронизация
# статуса задачи в заявку (доп. к плановому опросу раз в 15 минут, см. README)
@router.post("/task-update", status_code=status.HTTP_204_NO_CONTENT)
async def task_update_webhook(request: Request, background_tasks: BackgroundTasks):
    form = dict(await request.form())
    if not verify_token(form):
        raise HTTPException(status_code=403, detail="Invalid application_token")
    background_tasks.add_task(handle_task_update_webhook, form)


# Исходящие вебхуки Bitrix24 на события ONCRMDEALADD/ONCRMDEALUPDATE — один и
# тот же обработчик на оба события (см. README «Вебхуки внешних интеграций»
# для инструкции по настройке в Bitrix и нужной области "CRM" у BITRIX_WEBHOOK_URL)
@router.post("/deal", status_code=status.HTTP_204_NO_CONTENT)
async def deal_webhook(request: Request, background_tasks: BackgroundTasks):
    form = dict(await request.form())
    if not verify_token(form):
        logger.warning(
            "Bitrix deal webhook: event=%r deal_id=%r invalid application_token",
            str(form.get("event") or "")[:40], str(form.get("data[FIELDS][ID]") or "")[:24],
        )
        raise HTTPException(status_code=403, detail="Invalid application_token")
    background_tasks.add_task(handle_deal_event, form)


@router.post("/reclamation", status_code=status.HTTP_204_NO_CONTENT)
async def reclamation_webhook(request: Request, background_tasks: BackgroundTasks):
    form = dict(await request.form())
    if not verify_token(form):
        raise HTTPException(status_code=403, detail="Invalid application_token")
    background_tasks.add_task(handle_reclamation_webhook, form)


# Исходящий вебхук Bitrix24 на событие ONCRMDYNAMICITEMDELETE — отдельным
# роутом, а не общим с обновлением: обработка принципиально разная (по
# удалению карточку уже не дотянуть через crm.item.get)
@router.post("/reclamation-delete", status_code=status.HTTP_204_NO_CONTENT)
async def reclamation_delete_webhook(request: Request, background_tasks: BackgroundTasks):
    form = dict(await request.form())
    if not verify_token(form):
        raise HTTPException(status_code=403, detail="Invalid application_token")
    background_tasks.add_task(handle_reclamation_delete_webhook, form)
