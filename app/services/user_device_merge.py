"""Transfer current device bindings while preserving both panel users."""

from sqlalchemy.orm import Session

from app.db import crud
from app.db.models import User, UserDevice
from app.models.user import UserModify, UserStatus, UserStatusModify


class DeviceMergeNotFound(Exception):
    """One of the requested panel users does not exist."""


class DeviceMergeForbidden(Exception):
    """Requested users do not belong to the supplied bot."""


class DeviceMergeDisabled(Exception):
    def __init__(self, target=None):
        self.target = target


class DeviceMergeExtraCredit(Exception):
    """The source still owns purchased extra traffic."""


class DeviceMergeAmbiguous(Exception):
    """Both users have a device without a reliable hardware identifier."""


def _commit_disabled_access(db: Session, user: User) -> None:
    """Persist delivery for offline nodes in the same transaction as the merge."""
    from app.services import bot_access_delivery

    change = bot_access_delivery.describe_access(user)
    bot_access_delivery.record_users_access(db, [change])
    try:
        db.commit()
    finally:
        # Even if the commit acknowledgement is lost, delivery re-reads current access.
        try:
            bot_access_delivery.queue_master_access([change])
        finally:
            bot_access_delivery.schedule_ready_nodes()
    db.refresh(user)


def merge_devices(
    db: Session, *, bot_username: str, source_username: str, target_username: str, moving_owner: bool = False
) -> User:
    """Copy current bindings and disable the source in one transaction.

    Locks both owners in ID order, then their devices. Repeating the operation
    never reactivates detached/revoked target devices or duplicates a HWID.
    """
    bot = crud.get_bot(db, bot_username)
    if bot is None:
        raise DeviceMergeForbidden
    users = (
        db.query(User)
        .filter(User.username.in_((source_username, target_username)))
        .order_by(User.id)
        .populate_existing()
        .with_for_update()
        .all()
    )
    by_username = {str(user.username).casefold(): user for user in users}
    source = by_username.get(source_username.casefold())
    target = by_username.get(target_username.casefold())
    if source is None or target is None:
        raise DeviceMergeNotFound
    if source.bot_id != bot.id or target.bot_id != bot.id:
        raise DeviceMergeForbidden
    if source.id == target.id:
        if source.status == UserStatus.disabled:
            raise DeviceMergeDisabled()
        return source

    devices = (
        db.query(UserDevice)
        .filter(UserDevice.user_id.in_((source.id, target.id)))
        .order_by(UserDevice.user_id, UserDevice.id)
        .with_for_update()
        .all()
    )
    if source.status == UserStatus.disabled:
        if source.device_merge_target_id == target.id:
            _commit_disabled_access(db, source)
            return source
        if moving_owner and source.device_merge_target_id is None:
            crud.update_user(db, target, UserModify(status=UserStatusModify.disabled), commit=False)
            _commit_disabled_access(db, target)
            raise DeviceMergeDisabled(target)
        raise DeviceMergeDisabled()

    if (source.bs_extra or 0) > 0:
        raise DeviceMergeExtraCredit
    _copy_bindings(db, source, target, devices)
    db.flush()
    crud.reconcile_disabled_user_devices(db, target, was_disabled=True)
    crud.update_user(db, source, UserModify(status=UserStatusModify.disabled), commit=False)
    source.device_merge_target_id = target.id
    _commit_disabled_access(db, source)
    return source


def _copy_bindings(db: Session, source: User, target: User, devices: list[UserDevice]) -> None:
    target_hwids = {device.hwid for device in devices if device.user_id == target.id}
    if crud.UNKNOWN_DEVICE_HWID in target_hwids and any(
        device.user_id == source.id
        and device.status in ("active", "limited")
        and device.hwid == crud.UNKNOWN_DEVICE_HWID
        for device in devices
    ):
        raise DeviceMergeAmbiguous
    for device in devices:
        if device.user_id != source.id or device.status not in ("active", "limited") or device.hwid in target_hwids:
            continue
        db.add(
            UserDevice(
                user_id=target.id,
                hwid=device.hwid,
                device_os=device.device_os,
                ver_os=device.ver_os,
                device_model=device.device_model,
                user_agent=device.user_agent,
                last_ip=device.last_ip,
                status="disabled" if target.status == UserStatus.disabled else device.status,
                first_seen=device.first_seen,
                linked_at=device.linked_at,
                last_seen=device.last_seen,
            )
        )
        target_hwids.add(device.hwid)
