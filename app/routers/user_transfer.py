from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app import logger
from app.db import Session, crud, get_db
from app.db.models import User as DBUser
from app.models.admin import Admin
from app.subscription.bot_settings import resolve_bot_settings
from app.subscription.subscription_url import resolve_subscription_url_prefix
from app.xray.host_addresses import resolve_host_addresses

router = APIRouter(tags=["User"], prefix="/api")


def _available_inbounds(bot) -> set[str]:
    return {
        host.inbound_tag
        for host in bot.hosts
        if not host.is_disabled and not host.is_placeholder and any(resolve_host_addresses(host))
    }


class BotUserTransfer(BaseModel):
    operation_id: UUID
    source_username: str = Field(min_length=1, max_length=64)
    target_username: str = Field(min_length=1, max_length=64)
    target_admin_username: str | None = Field(default=None, max_length=34)
    users: dict[str, bool] = Field(min_length=1)


@router.post("/users/transfer-bot")
def transfer_user_bot(
    transfer: BotUserTransfer,
    db: Session = Depends(get_db),
    admin: Admin = Depends(Admin.check_sudo_admin),
):
    """Transfer all existing VPN records for an account in one transaction."""
    source = crud.get_bot(db, transfer.source_username)
    target = crud.get_bot(db, transfer.target_username)
    if source is None or target is None or target.id == source.id or target.external_bot:
        raise HTTPException(400, "Invalid destination bot")
    target_admin = None
    if transfer.target_admin_username:
        target_admin = crud.get_admin(db, transfer.target_admin_username)
        if target_admin is None:
            raise HTTPException(400, "Destination panel administrator not found")
    users = (
        db.query(DBUser).filter(DBUser.username.in_(transfer.users)).order_by(DBUser.username).with_for_update().all()
    )
    names = {user.username for user in users}
    if any(required and name not in names for name, required in transfer.users.items()):
        raise HTTPException(409, "Previously issued VPN user not found")
    operation_id = str(transfer.operation_id)
    move = []
    for user in users:
        if user.bot_id == target.id and user.subscription_bot_transfer_id == operation_id:
            continue
        if user.bot_id != source.id:
            raise HTTPException(409, "VPN user is assigned to another bot")
        move.append(user)
    source_inbounds = _available_inbounds(source)
    target_inbounds = _available_inbounds(target)
    if move and not source_inbounds <= target_inbounds:
        raise HTTPException(409, "Destination bot does not provide hosts for all existing VPN inbounds")
    for user in move:
        if target_admin is not None:
            user.admin = target_admin
        if user.subscription_url_prefix_override is None:
            user.subscription_url_prefix_override = resolve_subscription_url_prefix(resolve_bot_settings(user))
        user.subscription_bot_transfer_id = operation_id
        user.bot = target
    db.commit()
    logger.info(
        "VPN account transferred between bots: operation_id=%s records=%s actor=%s",
        operation_id,
        len(move),
        admin.username,
    )
    return {"usernames": sorted(names)}
