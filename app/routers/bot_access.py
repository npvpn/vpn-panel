from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import xray
from app.db import get_db
from app.db.models import Bot
from app.services import bot_access

router = APIRouter(prefix="/api/bot-access", tags=["Bot access"])


@router.post("/users", response_model=bot_access.BotAccessUserResponse)
def create_user(
    payload: bot_access.BotAccessUserCreate,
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
    db: Session = Depends(get_db),
    bot: Bot = Depends(bot_access.require_bot_access),
):
    dbuser = bot_access.get_owned_user(db, bot, username)
    dbuser = bot_access.update_user(db, dbuser, payload)
    return bot_access.user_response(dbuser)


@router.post("/users/{username}/revoke_sub", response_model=bot_access.BotAccessUserResponse)
def revoke_user_sub(
    username: str,
    db: Session = Depends(get_db),
    bot: Bot = Depends(bot_access.require_bot_access),
):
    dbuser = bot_access.get_owned_user(db, bot, username)
    dbuser = bot_access.revoke_user_sub(db, dbuser)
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
