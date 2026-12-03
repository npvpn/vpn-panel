from __future__ import annotations

from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session

from app.db import get_db
from app.db.models import Bot
from app.services import bot_access

router = APIRouter(prefix="/api/bot-access", tags=["Bot access"])


@router.post("/users", response_model=bot_access.BotAccessUserResponse)
async def create_user(
    payload: bot_access.BotAccessUserCreate,
    bot_id: int = Depends(bot_access.authorize_mutation),
    session_factory=Depends(bot_access.mutation_session_factory),
):
    return await bot_access.run_mutation(bot_id, "create", session_factory=session_factory, payload=payload)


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
async def update_user(
    username: str,
    payload: bot_access.BotAccessUserModify,
    bot_id: int = Depends(bot_access.authorize_mutation),
    session_factory=Depends(bot_access.mutation_session_factory),
):
    return await bot_access.run_mutation(
        bot_id, "update", session_factory=session_factory, username=username, payload=payload
    )


@router.post("/users/{username}/revoke_sub", response_model=bot_access.BotAccessUserResponse)
async def revoke_user_sub(
    username: str,
    bot_id: int = Depends(bot_access.authorize_mutation),
    session_factory=Depends(bot_access.mutation_session_factory),
):
    return await bot_access.run_mutation(bot_id, "revoke", session_factory=session_factory, username=username)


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
