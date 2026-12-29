"""Privileged device merge for linked accounts."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.db import Session, get_db
from app.models.admin import Admin
from app.services.user_device_merge import (
    DeviceMergeAmbiguous,
    DeviceMergeDisabled,
    DeviceMergeExtraCredit,
    DeviceMergeForbidden,
    DeviceMergeNotFound,
    merge_devices,
)

router: APIRouter = APIRouter(tags=["User"], prefix="/api")


class DeviceMergeRequest(BaseModel):
    bot_username: str = Field(min_length=1, max_length=64)
    source_username: str = Field(min_length=1, max_length=34)
    target_username: str = Field(min_length=1, max_length=34)
    moving_owner: bool = False


@router.post("/users/merge-devices")
def merge_user_devices(
    body: DeviceMergeRequest,
    db: Annotated[Session, Depends(get_db)],
    _admin: Annotated[Admin, Depends(Admin.check_sudo_admin)],
) -> Any:
    try:
        merge_devices(db, **body.model_dump())
    except DeviceMergeNotFound as exc:
        raise HTTPException(status_code=404, detail="User not found") from exc
    except DeviceMergeForbidden as exc:
        raise HTTPException(status_code=403, detail="User belongs to another bot") from exc
    except DeviceMergeDisabled as exc:
        raise HTTPException(status_code=409, detail="Source subscription disabled") from exc
    except DeviceMergeExtraCredit as exc:
        raise HTTPException(status_code=409, detail="Source subscription has extra traffic remaining") from exc
    except DeviceMergeAmbiguous as exc:
        raise HTTPException(status_code=409, detail="Cannot merge devices without hardware identifiers") from exc
    return {"merged": True}
