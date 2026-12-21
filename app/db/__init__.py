import time

from fastapi import Depends
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.exc import TimeoutError as SATimeoutError
from sqlalchemy.orm import Session

from app import logger
from app.utils.db_metrics import db_checkout_slow_total, db_checkout_timeout_total
from app.utils.request_context import request_handler_var, request_id_var

from .base import Base, SessionLocal, engine  # noqa
from .request_admission import request_db_admission


def checkout_db_connection(db: Session) -> None:
    # Measure pool/connection checkout latency (helps detect DB stalls/locks/pool starvation)
    _t0 = time.monotonic()
    try:
        # Force a real connection checkout early, so we can attribute wait time
        db.connection()
    except SATimeoutError:
        db_checkout_timeout_total.inc()
        raise
    finally:
        waited_ms = int((time.monotonic() - _t0) * 1000)
        # Log only if notable; threshold can be tuned via env later if needed
        if waited_ms >= 200:
            db_checkout_slow_total.inc()
            logger.warning(
                "[db.checkout.slow] rid=%s handler=%s waited_ms=%d",
                request_id_var.get() or "-",
                request_handler_var.get() or "-",
                waited_ms,
            )


class GetDB:  # Context Manager
    def __init__(self):
        self.db = SessionLocal()

    def __enter__(self):
        checkout_db_connection(self.db)
        # Apply per-session settings to reduce lock contention and long waits
        try:
            # Shorten lock wait to fail fast instead of hanging indefinitely
            self.db.execute("SET SESSION innodb_lock_wait_timeout = 10")
        except Exception:
            pass
        try:
            # Lower isolation can reduce lock footprint for our scanning job
            self.db.execute("SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED")
        except Exception:
            pass
        return self.db

    def __exit__(self, exc_type, exc_value, traceback):
        if isinstance(exc_value, SQLAlchemyError):
            self.db.rollback()  # rollback on exception

        self.db.close()


def get_db(_admission: None = Depends(request_db_admission, scope="request")):  # Dependency
    with GetDB() as db:
        yield db


def get_db_for_sync_handler(_admission: None = Depends(request_db_admission, scope="request")):
    """Prepare a session without reserving a connection before a sync handler runs."""
    with SessionLocal() as db:
        yield db


from .crud import (
    create_admin,
    create_notification_reminder,  # noqa
    create_user,
    delete_notification_reminder,
    get_admin,
    get_admin_by_id,
    get_admin_by_telegram_id,
    get_admins,
    get_jwt_secret_key,
    get_notification_reminder,
    get_or_create_inbound,
    get_system_usage,
    get_tls_certificate,
    get_user,
    get_user_by_id,
    get_users,
    get_users_count,
    remove_admin,
    remove_user,
    reset_user_by_next,
    revoke_user_sub,
    set_owner,
    start_user_expire,
    update_admin,
    update_user,
    update_user_status,
    update_user_sub,
)
from .models import JWT, System, User  # noqa

__all__ = [
    "get_or_create_inbound",
    "get_user",
    "get_user_by_id",
    "get_users",
    "get_users_count",
    "create_user",
    "remove_user",
    "update_user",
    "update_user_status",
    "start_user_expire",
    "update_user_sub",
    "reset_user_by_next",
    "revoke_user_sub",
    "set_owner",
    "get_system_usage",
    "get_jwt_secret_key",
    "get_tls_certificate",
    "get_admin",
    "create_admin",
    "update_admin",
    "remove_admin",
    "get_admins",
    "get_admin_by_id",
    "get_admin_by_telegram_id",
    "create_notification_reminder",
    "get_notification_reminder",
    "delete_notification_reminder",
    "GetDB",
    "get_db",
    "get_db_for_sync_handler",
    "checkout_db_connection",
    "User",
    "System",
    "JWT",
    "Base",
    "Session",
]
