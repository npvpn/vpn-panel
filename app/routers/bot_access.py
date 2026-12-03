from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from fastapi.routing import APIRoute
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app import xray
from app.db import get_db
from app.db.models import Bot
from app.models.user import UserStatus
from app.services import bot_access


class BotAccessRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def confirmed_handler(request: Request):
            response = await handler(request)
            confirm = getattr(request.state, "confirm_bot_access", None)
            if confirm is not None and 200 <= response.status_code < 300:
                await run_in_threadpool(confirm)
            return response

        return confirmed_handler


router = APIRouter(prefix="/api/bot-access", tags=["Bot access"], route_class=BotAccessRoute)


def _sync_updated_user(bg: BackgroundTasks, dbuser) -> None:
    if dbuser.status in (UserStatus.active, UserStatus.on_hold):
        bg.add_task(xray.operations.update_user, dbuser=dbuser)
    else:
        bg.add_task(xray.operations.remove_user, dbuser=dbuser)


@router.post("/users", response_model=bot_access.BotAccessUserResponse)
def create_user(
    payload: bot_access.BotAccessUserCreate,
    bg: BackgroundTasks,
    db: Session = Depends(get_db),
    bot: Bot = Depends(bot_access.require_bot_access),
):
    if not xray.config.inbounds_by_protocol.get("vless"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Protocol vless is disabled on your server",
        )

    try:
        dbuser = bot_access.create_user(db, bot, payload)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="User already exists")

    bg.add_task(xray.operations.add_user, dbuser=dbuser)
    return bot_access.user_response(dbuser)


@router.get("/users", response_model=list[bot_access.BotAccessUserResponse])
def list_users(
    db: Session = Depends(get_db),
    bot: Bot = Depends(bot_access.require_bot_access),
):
    return [bot_access.user_response(dbuser) for dbuser in bot_access.list_users(db, bot)]


@router.get("/users/{username}", response_model=bot_access.BotAccessUserResponse)
def get_user(
    username: str,
    db: Session = Depends(get_db),
    bot: Bot = Depends(bot_access.require_bot_access),
):
    return bot_access.user_response(bot_access.get_owned_user(db, bot, username))


@router.put("/users/{username}", response_model=bot_access.BotAccessUserResponse)
def update_user(
    username: str,
    payload: bot_access.BotAccessUserModify,
    bg: BackgroundTasks,
    db: Session = Depends(get_db),
    bot: Bot = Depends(bot_access.require_bot_access),
):
    dbuser = bot_access.get_owned_user(db, bot, username)
    dbuser = bot_access.update_user(db, dbuser, payload)
    _sync_updated_user(bg, dbuser)
    return bot_access.user_response(dbuser)


@router.post("/users/{username}/revoke_sub", response_model=bot_access.BotAccessUserResponse)
def revoke_user_sub(
    username: str,
    bg: BackgroundTasks,
    db: Session = Depends(get_db),
    bot: Bot = Depends(bot_access.require_bot_access),
):
    dbuser = bot_access.get_owned_user(db, bot, username)
    dbuser = bot_access.revoke_user_sub(db, dbuser)
    if dbuser.status in (UserStatus.active, UserStatus.on_hold):
        bg.add_task(xray.operations.update_user, dbuser=dbuser)
    return bot_access.user_response(dbuser)


@router.get("/users/{username}/devices", response_model=list[bot_access.BotAccessDeviceResponse])
def list_devices(
    username: str,
    db: Session = Depends(get_db),
    bot: Bot = Depends(bot_access.require_bot_access),
):
    dbuser = bot_access.get_owned_user(db, bot, username)
    return [bot_access.device_response(device) for device in bot_access.list_devices(db, dbuser)]


@router.delete("/users/{username}/devices/{device_id}", status_code=status.HTTP_200_OK)
def delete_device(
    username: str,
    device_id: int,
    db: Session = Depends(get_db),
    bot: Bot = Depends(bot_access.require_bot_access),
):
    dbuser = bot_access.get_owned_user(db, bot, username)
    dbdevice = bot_access.get_owned_device(db, dbuser, device_id)
    bot_access.delete_device(db, dbdevice)
    return {"detail": "Device successfully deleted"}


@router.get("/hosts", response_model=list[bot_access.BotAccessHostResponse])
def list_hosts(
    db: Session = Depends(get_db),
    bot: Bot = Depends(bot_access.require_bot_access),
):
    return bot_access.list_host_remarks(db, bot)
