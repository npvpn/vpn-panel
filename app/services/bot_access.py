from __future__ import annotations

import asyncio
import hashlib
import re
from _thread import LockType
from contextlib import contextmanager
from datetime import datetime
from threading import BoundedSemaphore, Lock
from typing import Literal, cast

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import logger, xray
from app.db import GetDB, crud, get_db
from app.db.models import Bot, ProxyHost, User, UserDevice
from app.models.user import USERNAME_REGEXP, UserCreate, UserModify
from app.utils.concurrency import get_xray_executor
from app.xray.host_addresses import host_allowed_for_bot
from config import XRAY_THREAD_POOL_SIZE

_bearer = HTTPBearer(auto_error=False)
_VISION_FLOW = "xtls-rprx-vision"
_strict_slots = BoundedSemaphore(max(1, XRAY_THREAD_POOL_SIZE))


async def mutation_session_factory():
    """Return the session context factory; opening it belongs to the worker."""
    return GetDB


async def _run_strict_worker(work):
    if not _strict_slots.acquire(blocking=False):
        raise HTTPException(status_code=503, detail="User access synchronization is busy")
    try:
        future = asyncio.get_running_loop().run_in_executor(get_xray_executor(), work)
    except BaseException:
        _strict_slots.release()
        raise
    future.add_done_callback(lambda _: _strict_slots.release())
    return await asyncio.shield(future)


async def authorize_mutation(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    session_factory=Depends(mutation_session_factory),
) -> int:
    # Authentication precedes request-model validation, preserving pending-token
    # promotion even when the endpoint later answers 422. Its worker owns and
    # closes this short session; only the scalar identity crosses the boundary.

    def authenticate():
        with session_factory() as db:
            return int(require_bot_access(credentials, db).id)

    return await _run_strict_worker(authenticate)


async def run_mutation(bot_id: int, operation: str, *, session_factory=GetDB, username=None, payload=None):
    """Await RPC on XRay's bounded executor; its worker owns the DB lifecycle.

    Admission fails fast instead of accumulating an unbounded queue of sessions.
    Cancellation of the HTTP waiter does not cancel a running DB transaction.
    """

    def execute():
        with session_factory() as db:
            bot = db.get(Bot, bot_id)
            if bot is None:
                raise _unauthorized()
            if operation == "create":
                if not xray.config.inbounds_by_protocol.get("vless"):
                    raise HTTPException(status_code=400, detail="Protocol vless is disabled on your server")
                try:
                    user = create_user(db, bot, payload)
                except IntegrityError:
                    db.rollback()
                    raise HTTPException(status_code=409, detail="User already exists") from None
            else:
                user = get_owned_user(db, bot, username)
                user = update_user(db, user, payload) if operation == "update" else revoke_user_sub(db, user)
            return user_response(user)

    return await _run_strict_worker(execute)


_mutation_locks_guard = Lock()
_mutation_locks: dict[tuple[int, str], tuple[LockType, int]] = {}


@contextmanager
def _local_mutation_guard(key: tuple[int, str]):
    with _mutation_locks_guard:
        lock, references = _mutation_locks.get(key, (Lock(), 0))
        # Count holders and waiters before waiting, so a released holder cannot
        # drop the shared lock while another request is still about to acquire it.
        _mutation_locks[key] = (lock, references + 1)
    try:
        with lock:
            yield
    finally:
        with _mutation_locks_guard:
            _, references = _mutation_locks[key]
            if references == 1:
                del _mutation_locks[key]
            else:
                _mutation_locks[key] = (lock, references - 1)


def _cleanup_failed_mutation(db: Session, bot_id: int, user: str) -> None:
    for step in ("rollback", "close"):
        try:
            getattr(db, step)()
            return
        except Exception as exc:
            # A lost commit acknowledgement can leave the session committed or
            # disconnected. Cleanup must not mask the 503 or expose driver data.
            logger.error(
                "[bot_access.transaction] cleanup_failed bot=%s user=%s step=%s error_type=%s",
                bot_id,
                user,
                step,
                type(exc).__name__,
            )


@contextmanager
def _user_mutation_guard(db: Session, bot_id: int, username: str):
    # Queued requests must not retain auth/read connections while waiting for
    # a local guard: they could otherwise starve its active mutation of the pool.
    db.rollback()
    with _local_mutation_guard((bot_id, username)):
        # Auth/ownership reads can predate the local lock. Reset their read
        # transaction before loading the current user with SELECT FOR UPDATE.
        db.rollback()
        try:
            yield
        except Exception:
            _cleanup_failed_mutation(db, bot_id, username)
            raise


def _lock_owned_user(db: Session, bot_id: int, username: str) -> User:
    dbuser = (
        db.query(User)
        .filter(User.username == username, User.bot_id == bot_id)
        .populate_existing()
        .with_for_update()
        .first()
    )
    if dbuser is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    return dbuser


class BotAccessUserCreate(BaseModel):
    username: str
    proxies: dict
    expire: int = Field(ge=0)
    device_limit: int = Field(ge=0, le=2_147_483_647)

    @field_validator("username")
    @classmethod
    def valid_username(cls, value: str) -> str:
        if re.fullmatch(r"w?[0-9]+_[0-9]+", value, flags=re.IGNORECASE):
            raise ValueError("username is reserved for native users")
        if not USERNAME_REGEXP.match(value):
            raise ValueError("invalid username")
        return value

    @field_validator("proxies")
    @classmethod
    def only_vision_vless(cls, value: dict) -> dict:
        if value != {"vless": {"flow": _VISION_FLOW}}:
            raise ValueError("proxies must contain only vless with xtls-rprx-vision flow")
        return value


class BotAccessUserModify(BaseModel):
    expire: int | None = Field(default=None, ge=0)
    device_limit: int | None = Field(default=None, ge=0, le=2_147_483_647)
    status: Literal["active", "disabled"] | None = None
    model_config = ConfigDict(extra="forbid")


class BotAccessUserResponse(BaseModel):
    username: str
    status: str
    expire: int | None
    device_limit: int | None
    subscription_url: str


class BotAccessDeviceResponse(BaseModel):
    id: int
    device_model: str | None
    device_os: str | None
    ver_os: str | None
    status: str
    last_seen: datetime
    last_ip: str | None


class BotAccessHostResponse(BaseModel):
    remark: str


def require_bot_access(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    db: Session = Depends(get_db),
) -> Bot:
    if credentials is None or credentials.scheme.lower() != "bearer" or not credentials.credentials:
        raise _unauthorized()

    token_hash = hashlib.sha256(credentials.credentials.encode("utf-8")).hexdigest()
    bot = db.query(Bot).filter(Bot.api_token_hash == token_hash).first()
    if bot is not None:
        return bot

    bot = (
        db.query(Bot)
        .filter(Bot.api_token_pending_hash == token_hash, Bot.api_token_pending_expires_at > datetime.utcnow())
        .first()
    )
    if bot is None:
        raise _unauthorized()
    # Successful bearer authentication confirms possession of the new key.
    # Finish promotion before endpoint side effects or BackgroundTasks exist.
    return _confirm_pending_bot_access(db, cast(int, bot.id), token_hash)


def _confirm_pending_bot_access(db: Session, bot_id: int, token_hash: str) -> Bot:
    bot = db.query(Bot).filter(Bot.id == bot_id).populate_existing().with_for_update().first()
    if bot is not None and bot.api_token_hash == token_hash:
        db.commit()
        return bot
    # Check the wall clock after acquiring the row lock. A timestamp captured
    # before SELECT/UPDATE waits (including statement-start NOW()) can be stale.
    now = datetime.utcnow()
    if (
        bot is None
        or bot.api_token_pending_hash != token_hash
        or bot.api_token_pending_expires_at is None
        or bot.api_token_pending_expires_at <= now
    ):
        db.rollback()
        raise _unauthorized()

    (
        db.query(Bot)
        .filter(
            Bot.id == bot_id,
            Bot.api_token_pending_hash == token_hash,
            Bot.api_token_pending_expires_at > now,
        )
        .update(
            {
                Bot.api_token_hash: token_hash,
                Bot.api_token_pending_hash: None,
                Bot.api_token_rotation_id: None,
                Bot.api_token_pending_expires_at: None,
            },
            synchronize_session=False,
        )
    )
    db.commit()
    bot = db.query(Bot).filter(Bot.api_token_hash == token_hash).populate_existing().first()
    if bot is None:
        raise _unauthorized()
    return bot


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _response(dbuser: User) -> BotAccessUserResponse:
    return BotAccessUserResponse(
        username=cast(str, dbuser.username),
        status=dbuser.status.value if hasattr(dbuser.status, "value") else str(dbuser.status),
        expire=cast(int | None, dbuser.expire),
        device_limit=cast(int | None, dbuser.device_limit),
        subscription_url=dbuser.subscription_url,
    )


def get_owned_user(db: Session, bot: Bot, username: str) -> User:
    dbuser = db.query(User).filter(User.username == username, User.bot_id == bot.id).first()
    if dbuser is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    return dbuser


def create_user(db: Session, bot: Bot, payload: BotAccessUserCreate) -> User:
    with _user_mutation_guard(db, cast(int, bot.id), payload.username):
        user = UserCreate.model_validate(
            {
                "username": payload.username,
                "proxies": payload.proxies,
                "inbounds": {},
                "expire": payload.expire,
                "device_limit": payload.device_limit,
                "bot_username": bot.username,
            }
        )
        dbuser = crud.create_user(db, user, admin=None, commit=False)
        return _project_and_commit(db, dbuser, previous=None)


def list_users(db: Session, bot: Bot) -> list[User]:
    return db.query(User).filter(User.bot_id == bot.id).order_by(User.username.asc()).all()


def update_user(db: Session, dbuser: User, payload: BotAccessUserModify) -> User:
    modify = UserModify.model_validate(payload.model_dump(exclude_unset=True))
    bot_id, username = cast(int, dbuser.bot_id), cast(str, dbuser.username)
    with _user_mutation_guard(db, bot_id, username):
        dbuser = _lock_owned_user(db, bot_id, username)
        previous = xray.operations.user_projection(dbuser)
        dbuser = crud.update_user(db, dbuser, modify, commit=False)
        return _project_and_commit(db, dbuser, previous)


def revoke_user_sub(db: Session, dbuser: User) -> User:
    bot_id, username = cast(int, dbuser.bot_id), cast(str, dbuser.username)
    with _user_mutation_guard(db, bot_id, username):
        dbuser = _lock_owned_user(db, bot_id, username)
        previous = xray.operations.user_projection(dbuser)
        dbuser = crud.revoke_user_sub(db, dbuser, commit=False)
        dbuser = crud.ensure_subscription_token(db, dbuser, commit=False)
        return _project_and_commit(db, dbuser, previous)


def _project_and_commit(db: Session, dbuser: User, previous) -> User:
    try:
        projection = xray.operations.StrictUserProjection(
            dbuser, previous, configured_nodes=crud.get_nodes(db, enabled=True, include_pending=True)
        )
    except Exception as exc:
        # No RPC has been attempted while assembling the projection, so there
        # is nothing to compensate.  Roll back the local mutation instead.
        logger.error(
            "[bot_access.projection] prepare_failed bot=%s user=%s error_type=%s",
            dbuser.bot_id,
            dbuser.username,
            type(exc).__name__,
        )
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to synchronize user access",
        ) from None
    try:
        projection.apply()
    except Exception as exc:
        if not projection.attempted:
            logger.error(
                "[bot_access.projection] failed bot=%s user=%s email=%s error_type=%s",
                projection.bot_id,
                projection.user_id,
                projection.current.email,
                type(exc).__name__,
            )
        try:
            # Keep the mutation session's user-row lock until all best-effort
            # compensation finishes; another worker must not project in between.
            projection.compensate()
        finally:
            _cleanup_failed_mutation(db, cast(int, projection.bot_id), projection.current.email)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to synchronize user access",
        ) from None
    try:
        db.commit()
    except Exception as exc:
        # The server may have committed and released its row lock before the
        # acknowledgement was lost. Restoring our old projection could overwrite
        # a later mutation already confirmed by another web worker.
        logger.error(
            "[bot_access.projection] commit_uncertain bot=%s user=%s email=%s error_type=%s",
            projection.bot_id,
            projection.user_id,
            projection.current.email,
            type(exc).__name__,
        )
        _cleanup_failed_mutation(db, cast(int, projection.bot_id), projection.current.email)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to confirm user access",
        ) from None
    # Expired attributes reload when the response is built after the guard exits.
    # Reacquiring a pool connection here could block while holding the local lock.
    return dbuser


def user_response(dbuser: User) -> BotAccessUserResponse:
    return _response(dbuser)


def list_devices(db: Session, dbuser: User) -> list[UserDevice]:
    return crud.get_user_devices(db, dbuser)


def get_owned_device(db: Session, dbuser: User, device_id: int) -> UserDevice:
    dbdevice = crud.get_user_device(db, dbuser, device_id)
    if dbdevice is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Device not found")
    return dbdevice


def delete_device(db: Session, dbdevice: UserDevice) -> None:
    crud.delete_user_device(db, dbdevice)


def device_response(dbdevice: UserDevice) -> BotAccessDeviceResponse:
    return BotAccessDeviceResponse(
        id=cast(int, dbdevice.id),
        device_model=cast(str | None, dbdevice.device_model),
        device_os=cast(str | None, dbdevice.device_os),
        ver_os=cast(str | None, dbdevice.ver_os),
        status=cast(str, dbdevice.status),
        last_seen=cast(datetime, dbdevice.last_seen),
        last_ip=cast(str | None, dbdevice.last_ip),
    )


def list_host_remarks(db: Session, bot: Bot) -> list[BotAccessHostResponse]:
    panel_bot_count = crud.count_bots(db)
    hosts = db.query(ProxyHost).order_by(ProxyHost.order.asc(), ProxyHost.id.asc()).all()
    remarks: list[BotAccessHostResponse] = []
    for host in hosts:
        if host.is_disabled or host.is_hidden or host.is_placeholder:
            continue
        if not host_allowed_for_bot(host.bot_usernames, bot.username, panel_bot_count=panel_bot_count):
            continue
        remarks.append(BotAccessHostResponse(remark=host.remark))
    return remarks
