from __future__ import annotations

import asyncio
import hashlib
import json
from _thread import LockType
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from threading import BoundedSemaphore, Lock
from typing import Any, Literal, cast
from uuid import uuid4

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import inspect
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import logger, xray
from app.db import GetDB, crud, get_db
from app.db.models import Bot, BotAccessRevocation, Node, ProxyHost, User, UserDevice
from app.models.user import USERNAME_REGEXP, UserCreate, UserModify
from app.services.bot_access_recovery import RecoveryQueue
from app.services.user_delivery_lock import delivery_lock
from app.utils.concurrency import get_xray_executor
from app.xray.host_addresses import host_allowed_for_bot
from config import XRAY_THREAD_POOL_SIZE

_bearer = HTTPBearer(auto_error=False)
_VISION_FLOW = "xtls-rprx-vision"
_strict_slots = BoundedSemaphore(max(1, XRAY_THREAD_POOL_SIZE))
_delivery_slots = BoundedSemaphore(max(1, XRAY_THREAD_POOL_SIZE))
_delivery_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="bot-access-delivery")
_recovery_slots = BoundedSemaphore(4096)
_recovery_queue = RecoveryQueue(_recovery_slots.release)


class _CommitUncertain(HTTPException):
    def __init__(self, user_id: int):
        super().__init__(status_code=503, detail="Unable to confirm user access")
        self.user_id = user_id


class _DeliveryStateUnstable(RuntimeError):
    pass


class _RetryProjectionError(RuntimeError):
    def __init__(self, targets):
        self.targets = set(targets)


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
    """Commit on the bounded executor; a separate worker delivers to XRay.

    Admission fails fast instead of accumulating an unbounded queue of sessions.
    Cancellation of the HTTP waiter does not cancel a running DB transaction.
    """

    def execute():
        if not _delivery_slots.acquire(blocking=False):
            raise HTTPException(status_code=503, detail="User access synchronization is busy")
        if not _recovery_slots.acquire(blocking=False):
            _delivery_slots.release()
            raise HTTPException(status_code=503, detail="User access recovery is busy")
        try:
            _recovery_queue.ensure_started()
        except Exception as exc:
            _recovery_slots.release()
            _delivery_slots.release()
            logger.error("[bot_access.recovery] admission_failed error_type=%s", type(exc).__name__)
            raise HTTPException(status_code=503, detail="User access recovery is busy") from None
        decision: Future[int | None] = Future()
        delivery_username = username if username is not None else getattr(payload, "username", None)
        delivery_started = [False]
        observed_failures = set()

        def deliver_after_commit():
            user_id = decision.result()
            if user_id is not None:
                if operation == "revoke":
                    email = f"{user_id}.{delivery_username}" if delivery_username is not None else None
                    return project_user_access(
                        bot_id, user_id, session_factory, True, None, email, None, delivery_started, observed_failures
                    )
                return project_user_access(
                    bot_id, user_id, session_factory, False, None, None, None, delivery_started, observed_failures
                )

        try:
            future = _delivery_executor.submit(deliver_after_commit)
        except Exception as exc:
            _delivery_slots.release()
            _recovery_slots.release()
            logger.error("[bot_access.delivery] admission_failed bot=%s error_type=%s", bot_id, type(exc).__name__)
            raise HTTPException(status_code=503, detail="User access synchronization is busy") from None

        def finished(done):
            needs_retry = False
            full = False
            targets = None
            try:
                targets = done.result()
                needs_retry = bool(targets)
            except Exception as exc:
                user_id = decision.result() if decision.done() else None
                logger.error(
                    "[bot_access.delivery] failed bot=%s user=%s error_type=%s", bot_id, user_id, type(exc).__name__
                )
                targets = set(observed_failures) or None
                needs_retry = True
                full = True
            user_id = decision.result() if decision.done() else None
            try:
                if needs_retry and user_id is not None:
                    email = f"{user_id}.{delivery_username}" if delivery_username is not None else None

                    def reconcile(targets, full):
                        observed_failures.update(targets)
                        try:
                            return project_user_access(
                                bot_id,
                                user_id,
                                session_factory,
                                operation == "revoke" or delivery_started[0],
                                None if full else targets,
                                email,
                                targets if full else None,
                                delivery_started,
                                observed_failures,
                            )
                        except Exception as exc:
                            raise _RetryProjectionError(observed_failures) from exc

                    # A scoped retry may acquire panel reconciliation rights later;
                    # keep it separate so a newer scoped job cannot replace it.
                    scope = True if operation == "revoke" or delivery_started[0] else object()
                    _recovery_queue.enqueue((bot_id, user_id, scope), reconcile, targets, full)
                else:
                    _recovery_slots.release()
            finally:
                _delivery_slots.release()

        future.add_done_callback(finished)

        try:
            with session_factory() as db:
                bot = db.get(Bot, bot_id)
                if bot is None:
                    raise _unauthorized()
                try:
                    if operation == "create":
                        if not xray.config.inbounds_by_protocol.get("vless"):
                            raise HTTPException(status_code=400, detail="Protocol vless is disabled on your server")
                        user = create_user(db, bot, payload)
                    else:
                        user = get_owned_user(db, bot, username)
                        delivery_username = str(user.username)
                        user = update_user(db, user, payload) if operation == "update" else revoke_user_sub(db, user)
                except IntegrityError:
                    db.rollback()
                    if operation == "create":
                        raise HTTPException(status_code=409, detail="User already exists") from None
                    raise
                except HTTPException as exc:
                    uncertain_id = getattr(exc, "user_id", None)
                    if uncertain_id is not None:
                        decision.set_result(uncertain_id)
                    raise
                decision.set_result(int(inspect(user).identity[0]))
                owned = (
                    db.query(User)
                    .filter(User.id == inspect(user).identity[0], User.bot_id == bot_id)
                    .populate_existing()
                    .first()
                )
                if owned is None:
                    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
                return user_response(owned)
        finally:
            if not decision.done():
                decision.set_result(None)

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
        _commit_user(db, dbuser)
        return dbuser


def _commit_user(db: Session, user: User) -> None:
    bot_id, user_id = int(user.bot_id), int(user.id)
    try:
        db.commit()
    except IntegrityError:
        raise
    except Exception as exc:
        logger.error(
            "[bot_access.transaction] commit_uncertain bot=%s user=%s error_type=%s",
            bot_id,
            user_id,
            type(exc).__name__,
        )
        raise _CommitUncertain(user_id) from None


def project_user_access(
    bot_id: int,
    user_id: int,
    session_factory=GetDB,
    reconcile_owner=False,
    targets_only=None,
    email=None,
    pending_targets=None,
    delivery_started=None,
    observed_failures=None,
    authoritative_targets=False,
):
    """Apply the latest committed state without holding a DB session during RPC."""
    with delivery_lock(user_id):
        previous = None
        previous_state: tuple[object, ...] | None = None
        failed = None
        state: tuple[object, ...]
        # A continuously changing user must not occupy a delivery worker forever.
        for _ in range(3):
            with session_factory() as db:
                stale_projection = None
                user = db.query(User).filter(User.id == user_id, User.bot_id == bot_id).populate_existing().first()
                if user is None:
                    # Once delivery has started, repair any stale effect using
                    # the current owner's state; before then preserve isolation.
                    user = db.query(User).filter(User.id == user_id).populate_existing().first()
                    if user is not None and previous is None and not reconcile_owner:
                        return
                if user is None:
                    if previous is None and email is None:
                        return
                    projection = xray.operations.StrictUserProjection.for_removed(
                        bot_id, user_id, previous.email if previous is not None else email
                    )
                    blocked_node_ids = set()
                    state = ("removed",)
                else:
                    if email is not None and email != f"{user.id}.{user.username}":
                        stale_projection = xray.operations.StrictUserProjection.for_removed(bot_id, user_id, email)
                    blocked_node_ids = crud.get_blocked_bs_node_ids(db, user_id)
                    state = (
                        str(user.status),
                        json.dumps(user.inbounds, sort_keys=True, default=str),
                        json.dumps(
                            [(proxy.type, proxy.settings) for proxy in user.proxies], sort_keys=True, default=str
                        ),
                        frozenset(blocked_node_ids),
                    )
                    projection = xray.operations.StrictUserProjection(user, previous=None)
                    state += (frozenset(projection.denied),)
            if stale_projection is not None:
                stale_failed = stale_projection.apply_available(
                    targets_only=targets_only,
                    pending_targets=pending_targets,
                    authoritative_targets=authoritative_targets,
                )
                if stale_failed:
                    return stale_failed
            if previous_state == state:
                return failed
            if previous_state is not None and not authoritative_targets:
                targets_only = None
                pending_targets = set(pending_targets or ()) | set(failed or ())
            if delivery_started is not None:
                delivery_started[0] = True
            if targets_only is None:
                if pending_targets:
                    failed = projection.apply_available(
                        blocked_node_ids=blocked_node_ids, pending_targets=pending_targets
                    )
                else:
                    failed = projection.apply_available(blocked_node_ids=blocked_node_ids)
            else:
                if authoritative_targets:
                    failed = projection.apply_available(
                        blocked_node_ids=blocked_node_ids, targets_only=targets_only, authoritative_targets=True
                    )
                else:
                    failed = projection.apply_available(blocked_node_ids=blocked_node_ids, targets_only=targets_only)
            if observed_failures is not None:
                observed_failures.clear()
                observed_failures.update(failed or ())
            previous = projection.current
            previous_state = state
        logger.error("[bot_access.delivery] state_changed_repeatedly bot=%s user=%s", bot_id, user_id)
        raise _DeliveryStateUnstable("User changed repeatedly during delivery")


def list_users(db: Session, bot: Bot) -> list[User]:
    return db.query(User).filter(User.bot_id == bot.id).order_by(User.username.asc()).all()


def update_user(db: Session, dbuser: User, payload: BotAccessUserModify) -> User:
    modify = UserModify.model_validate(payload.model_dump(exclude_unset=True))
    bot_id, username = cast(int, dbuser.bot_id), cast(str, dbuser.username)
    with _user_mutation_guard(db, bot_id, username):
        dbuser = _lock_owned_user(db, bot_id, username)
        dbuser = crud.update_user(db, dbuser, modify, commit=False)
        _commit_user(db, dbuser)
        return dbuser


def revoke_user_sub(db: Session, dbuser: User) -> User:
    bot_id, username = cast(int, dbuser.bot_id), cast(str, dbuser.username)
    with _user_mutation_guard(db, bot_id, username):
        dbuser = _lock_owned_user(db, bot_id, username)
        dbuser = crud.revoke_user_sub(db, dbuser, commit=False)
        dbuser = crud.ensure_subscription_token(db, dbuser, commit=False)
        email = f"{dbuser.id}.{username}"
        values = [
            {
                "id": str(uuid4()),
                "node_id": node_id,
                "bot_id": bot_id,
                "user_id": dbuser.id,
                "email": email,
                "created_at": datetime.utcnow(),
            }
            for (node_id,) in db.query(Node.id).all()
        ]
        if values:
            table = cast(Any, BotAccessRevocation.__table__)
            stmt: Any
            if db.get_bind().dialect.name == "mysql":
                stmt = mysql_insert(table).values(values)
                stmt = stmt.on_duplicate_key_update(
                    id=stmt.inserted.id,
                    bot_id=stmt.inserted.bot_id,
                    attempted_at=None,
                )
            else:
                sqlite_stmt = sqlite_insert(table).values(values)
                stmt = sqlite_stmt.on_conflict_do_update(
                    index_elements=[table.c.node_id, table.c.user_id, table.c.email],
                    set_={
                        "id": sqlite_stmt.excluded.id,
                        "bot_id": sqlite_stmt.excluded.bot_id,
                        "attempted_at": None,
                    },
                )
            db.execute(stmt)
        try:
            _commit_user(db, dbuser)
        finally:
            # A commit may succeed remotely while its acknowledgement is lost.
            # A separate session will see either committed work or nothing.
            from app.services.bot_access_delivery import schedule_ready_nodes

            schedule_ready_nodes()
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
    panel_bot_count = crud.count_host_access_bots(db)
    hosts = db.query(ProxyHost).order_by(ProxyHost.order.asc(), ProxyHost.id.asc()).all()
    remarks: list[BotAccessHostResponse] = []
    for host in hosts:
        if host.is_disabled or host.is_hidden or host.is_placeholder:
            continue
        if not host_allowed_for_bot(host.bot_usernames, bot.username, panel_bot_count=panel_bot_count):
            continue
        remarks.append(BotAccessHostResponse(remark=host.remark))
    return remarks
