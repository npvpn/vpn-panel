from sqlalchemy import update

from app.db import Session, crud
from app.db.models import User
from app.subscription.bot_settings import resolve_bot_settings
from app.subscription.subscription_url import resolve_subscription_url_prefix


class InvalidTransferDestination(ValueError):
    pass


class UserTransferConflict(ValueError):
    pass


def transfer_users(
    db: Session,
    *,
    operation_id: str,
    source_username: str,
    target_username: str,
    target_admin_username: str | None,
    requested_users: dict[str, bool],
) -> tuple[list[str], int]:
    """Move the whole batch atomically, accepting repeats of the same operation."""
    source = crud.get_bot(db, source_username)
    target = crud.get_bot(db, target_username)
    if source is None or target is None or target.id == source.id or target.external_bot:
        raise InvalidTransferDestination("Invalid destination bot")
    target_admin = crud.get_admin(db, target_admin_username) if target_admin_username else None
    if target_admin_username and target_admin is None:
        raise InvalidTransferDestination("Destination panel administrator not found")

    users = db.query(User).filter(User.username.in_(requested_users)).order_by(User.username).with_for_update().all()
    names = {user.username for user in users}
    matched_names = {name.lower() for name in names}
    if any(required and name.lower() not in matched_names for name, required in requested_users.items()):
        raise UserTransferConflict("Previously issued VPN user not found")

    moved = 0
    for user in users:
        if user.bot_id == target.id and user.subscription_bot_transfer_id == operation_id:
            continue
        if user.bot_id != source.id:
            db.rollback()
            raise UserTransferConflict("VPN user is assigned to another bot")

        prefix = user.subscription_url_prefix_override
        if prefix is None:
            prefix = resolve_subscription_url_prefix(resolve_bot_settings(user))
        result = db.execute(
            update(User)
            .where(User.id == user.id, User.bot_id == source.id)
            .values(
                admin_id=target_admin.id if target_admin is not None else None,
                bot_id=target.id,
                subscription_bot_transfer_id=operation_id,
                subscription_url_prefix_override=prefix,
            )
            .execution_options(synchronize_session=False)
        )
        if result.rowcount == 1:
            moved += 1
            continue

        # SQLite does not acquire a row lock for SELECT FOR UPDATE.
        db.refresh(user)
        if user.bot_id != target.id or user.subscription_bot_transfer_id != operation_id:
            db.rollback()
            raise UserTransferConflict("VPN user is assigned to another bot")
    db.commit()
    return sorted(names), moved
