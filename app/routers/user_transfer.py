from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app import logger
from app.db import Session, get_db
from app.models.admin import Admin
from app.services.user_transfer import InvalidTransferDestination, UserTransferConflict, transfer_users

router: APIRouter = APIRouter(tags=["User"], prefix="/api")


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
) -> dict[str, list[str]]:
    """Transfer all existing VPN records for an account in one transaction."""
    operation_id = str(transfer.operation_id)
    try:
        names, moved = transfer_users(
            db,
            operation_id=operation_id,
            source_username=transfer.source_username,
            target_username=transfer.target_username,
            target_admin_username=transfer.target_admin_username,
            requested_users=transfer.users,
        )
    except InvalidTransferDestination as exc:
        raise HTTPException(400, str(exc)) from exc
    except UserTransferConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    logger.info(
        "VPN account transferred between bots: operation_id=%s records=%s actor=%s",
        operation_id,
        moved,
        admin.username,
    )
    return {"usernames": names}
