from __future__ import annotations

import hashlib
from _thread import LockType
from contextlib import ExitStack, contextmanager
from datetime import datetime
from threading import Lock
from typing import Literal, cast

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import xray
from app.db import crud, get_db
from app.db.models import Bot, ProxyHost, User, UserDevice
from app.models.user import USERNAME_REGEXP, UserCreate, UserModify
from app.xray.host_addresses import host_allowed_for_bot

_bearer = HTTPBearer(auto_error=False)
_VISION_FLOW = "xtls-rprx-vision"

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


@contextmanager
def _user_mutation_guard(db: Session, bot_id: int, username: str):
    # Auth/ownership reads may have opened a repeatable-read snapshot before
    # waiting for the guard. Drop that read transaction and reload under the lock.
    db.rollback()
    engine = db.get_bind().engine
    with ExitStack() as stack:
        if engine.dialect.name == "mysql":
            # This dedicated connection owns the advisory lock independently of
            # the mutation session's commit/rollback, including compensation.
            connection = stack.enter_context(engine.connect())
            digest = hashlib.sha256(f"{bot_id}:{username}".encode()).hexdigest()
            name = f"bot-access-{digest[:48]}"
            if connection.scalar(text("SELECT GET_LOCK(:name, 30)"), {"name": name}) != 1:
                raise HTTPException(status_code=503, detail="User access mutation is busy")

            def release():
                try:
                    connection.execute(text("SELECT RELEASE_LOCK(:name)"), {"name": name})
                except Exception:
                    # Do not return a connection still owning a named lock to
                    # the pool if an explicit release cannot be confirmed.
                    connection.invalidate()
                    raise

            stack.callback(release)
        else:
            stack.enter_context(_local_mutation_guard((bot_id, username)))
        try:
            yield
        except Exception:
            db.rollback()
            raise


class BotAccessUserCreate(BaseModel):
    username: str
    proxies: dict
    expire: int = Field(ge=0)
    device_limit: int = Field(ge=0)

    @field_validator("username")
    @classmethod
    def valid_username(cls, value: str) -> str:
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
    device_limit: int | None = Field(default=None, ge=0)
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
    with _user_mutation_guard(db, cast(int, dbuser.bot_id), cast(str, dbuser.username)):
        db.refresh(dbuser)
        previous = xray.operations.user_projection(dbuser)
        dbuser = crud.update_user(db, dbuser, modify, commit=False)
        return _project_and_commit(db, dbuser, previous)


def revoke_user_sub(db: Session, dbuser: User) -> User:
    with _user_mutation_guard(db, cast(int, dbuser.bot_id), cast(str, dbuser.username)):
        db.refresh(dbuser)
        previous = xray.operations.user_projection(dbuser)
        dbuser = crud.revoke_user_sub(db, dbuser, commit=False)
        dbuser = crud.ensure_subscription_token(db, dbuser, commit=False)
        return _project_and_commit(db, dbuser, previous)


def _project_and_commit(db: Session, dbuser: User, previous) -> User:
    projection = xray.operations.StrictUserProjection(dbuser, previous)
    try:
        projection.apply()
        db.commit()
    except Exception:
        db.rollback()
        projection.compensate()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to synchronize user access",
        ) from None
    db.refresh(dbuser)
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
