"""Durable, per-node delivery of proxy credential changes."""

from collections.abc import Sequence
from datetime import datetime
from itertools import islice
from threading import Lock
from typing import Any, NamedTuple, cast
from uuid import uuid4

from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app import logger, xray
from app.db import GetDB
from app.db.models import BotAccessRevocation, Node, User
from app.models.node import NodeStatus
from app.services.bot_access_recovery import CONTINUE, RecoveryQueue

# A bounded number of workers, with at most one coalesced job per node. Offline
# nodes consume no in-memory slot; their obligations remain in the database.
_queues = [RecoveryQueue(lambda: None) for _ in range(8)]
_schedule_lock = Lock()
_BATCH = 100
_master_queue = RecoveryQueue(lambda: None)
_master_lock = Lock()


class AccessChange(NamedTuple):
    user_id: int
    bot_id: int
    email: str


_master_pending: dict[tuple[int, str], AccessChange] = {}


def describe_access(user: User) -> AccessChange:
    # Zero represents a legacy user without a bot. Delivery reconciles by user ID.
    return AccessChange(int(user.id), int(user.bot_id or 0), f"{user.id}.{user.username}")


def record_users_access(db: Session, changes: Sequence[AccessChange]) -> None:
    """Record obligations in the same transaction as the access changes."""
    if not changes:
        return
    now = datetime.utcnow()
    values = []
    for (node_id,) in db.query(Node.id).order_by(Node.id):
        for change in changes:
            values.append(
                {
                    # Replacing the ID fences acknowledgement of an older change.
                    "id": str(uuid4()),
                    "node_id": node_id,
                    "bot_id": change.bot_id,
                    "user_id": change.user_id,
                    "email": change.email,
                    "created_at": now,
                }
            )
            if len(values) == _BATCH:
                _upsert_obligations(db, values)
                values.clear()
    if values:
        _upsert_obligations(db, values)


def _upsert_obligations(db: Session, values: list[dict[str, Any]]) -> None:
    table = cast(Any, BotAccessRevocation.__table__)
    if db.get_bind().dialect.name == "mysql":
        stmt = mysql_insert(table).values(values)
        db.execute(stmt.on_duplicate_key_update(id=stmt.inserted.id, bot_id=stmt.inserted.bot_id, attempted_at=None))
    else:
        sqlite_stmt = sqlite_insert(table).values(values)
        db.execute(
            sqlite_stmt.on_conflict_do_update(
                index_elements=[table.c.node_id, table.c.user_id, table.c.email],
                set_={
                    "id": sqlite_stmt.excluded.id,
                    "bot_id": sqlite_stmt.excluded.bot_id,
                    "attempted_at": None,
                },
            )
        )


def record_user_access(db: Session, user: User) -> None:
    record_users_access(db, [describe_access(user)])


def queue_master_access(changes: Sequence[AccessChange]) -> None:
    # Master is a child process. Panel startup rebuilds its config from active
    # and on-hold users, so only remote endpoints need durable obligations.
    with _master_lock:
        _master_pending.update(((change.user_id, change.email), change) for change in changes)
        if _master_pending:
            _master_queue.enqueue(("master", 0), _drain_master_access, None)


def _drain_master_access(_targets, _full, session_factory=GetDB):
    from app.services.bot_access import project_user_access

    with _master_lock:
        pending = list(islice(_master_pending.items(), _BATCH))
    if not pending:
        return set()
    core = xray.core
    process = core.process
    if core.restarting:
        return {"master"}
    targets = {("master", tag) for tag in xray.config.inbounds_by_tag}
    any_failed = False
    for key, change in pending:
        failed = False
        # A stopped master will rebuild its clients from the DB on startup.
        if process and targets:
            try:
                failed = bool(
                    project_user_access(
                        change.bot_id,
                        change.user_id,
                        session_factory,
                        reconcile_owner=True,
                        targets_only=targets,
                        email=change.email,
                        authoritative_targets=True,
                    )
                )
            except Exception:
                logger.exception("[bot_access.delivery] master projection failed user=%s", change.user_id)
                failed = True
        if core.restarting or core.process is not process:
            # A replacement process may use a snapshot taken before this revocation.
            return {"master"}
        with _master_lock:
            if _master_pending.get(key) is change:
                # Move failures behind pending users. Do not lose a newer update.
                del _master_pending[key]
                if failed:
                    _master_pending[key] = change
        any_failed = any_failed or failed
    if any_failed:
        return {"master"}
    with _master_lock:
        return CONTINUE if _master_pending else set()


def _ready(node_id):
    from app.xray.operations import _get_ready_nodes

    node = xray.nodes.get(node_id)
    return node is not None and any(item is node for item in _get_ready_nodes())


def drain_node(node_id: int, session_factory=GetDB):
    """Deliver a bounded batch. Keep failed batches and yield after full successful batches."""
    from app.services.bot_access import project_user_access
    from app.xray.operations import _node_operation_lock, get_node_scheduler, restart_node

    if not _ready(node_id):
        return False
    node = xray.nodes[node_id]
    with session_factory() as db:
        if db.query(Node.status).filter(Node.id == node_id).scalar() == NodeStatus.disabled:
            return True
        rows = (
            db.query(BotAccessRevocation)
            .filter(BotAccessRevocation.node_id == node_id)
            .order_by(BotAccessRevocation.attempted_at, BotAccessRevocation.created_at, BotAccessRevocation.id)
            .limit(_BATCH)
            .all()
        )
        pending = [(row.id, row.bot_id, row.user_id, row.email) for row in rows]
    any_failed = False
    for item_id, bot_id, user_id, email in pending:
        if xray.nodes.get(node_id) is not node or not _ready(node_id):
            return False
        runtime_tags = getattr(node, "_bot_access_runtime_tags", None)
        if runtime_tags is None:
            # A node predating this process can run an old, unobservable config.
            # Apply an authoritative snapshot once before acknowledging debt.
            if getattr(node, "_bot_access_unusable_config", False) is not True:
                restart_node(node_id, manual=False)
            return False
        try:
            with get_node_scheduler().delivery(node_id), _node_operation_lock(node_id):
                if xray.nodes.get(node_id) is not node or not _ready(node_id):
                    return False
                runtime_tags = getattr(node, "_bot_access_runtime_tags", None)
                if runtime_tags is None:
                    return False
                targets = {(node_id, tag) for tag in runtime_tags}
                failed = project_user_access(
                    bot_id, user_id, session_factory, True, targets, email, authoritative_targets=True
                )
                if xray.nodes.get(node_id) is not node or not _ready(node_id):
                    return False
                if not failed:
                    with session_factory() as db:
                        db.query(BotAccessRevocation).filter(BotAccessRevocation.id == item_id).delete(
                            synchronize_session=False
                        )
                        db.commit()
                    continue
        except Exception:
            logger.exception("[bot_access.delivery] projection failed node=%s user=%s", node_id, user_id)
        any_failed = True
        with session_factory() as db:
            db.query(BotAccessRevocation).filter(BotAccessRevocation.id == item_id).update(
                {BotAccessRevocation.attempted_at: datetime.utcnow()}, synchronize_session=False
            )
            db.commit()
    if any_failed:
        return False
    return CONTINUE if len(pending) == _BATCH else True


def schedule_node(node_id: int) -> None:
    def run(_targets, _full):
        # A disconnected node will be scheduled again by the reconnect hook.
        if not _ready(node_id):
            return set()
        result = drain_node(node_id)
        if result is CONTINUE:
            return CONTINUE
        return set() if result else {node_id}

    try:
        if not _ready(node_id):
            return
        # enqueue coalesces repeated events for this node; serialise queue start.
        with _schedule_lock:
            _queues[node_id % len(_queues)].enqueue((node_id, node_id), run, None)
    except Exception:
        logger.exception("[bot_access.delivery] failed to schedule node=%s", node_id)


def schedule_ready_nodes() -> None:
    try:
        for node_id in list(xray.nodes):
            schedule_node(node_id)
    except Exception:
        logger.exception("[bot_access.delivery] failed to enumerate ready nodes")
