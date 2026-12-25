"""Durable, per-node delivery of proxy credential changes."""

from datetime import datetime
from threading import Lock
from typing import Any, cast
from uuid import uuid4

from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app import logger, xray
from app.db import GetDB
from app.db.models import BotAccessRevocation, Node, User
from app.services.bot_access_recovery import RecoveryQueue

# A bounded number of workers, with at most one coalesced job per node. Offline
# nodes consume no in-memory slot; their obligations remain in the database.
_queues = [RecoveryQueue(lambda: None) for _ in range(8)]
_schedule_lock = Lock()
_BATCH = 100


def record_user_access(db: Session, user: User) -> None:
    """Record an obligation in the same transaction as the credential change."""
    email = f"{user.id}.{user.username}"
    now = datetime.utcnow()
    values = [
        {
            # Replacing the ID fences acknowledgement of an older change.
            "id": str(uuid4()),
            "node_id": node_id,
            # Zero represents a legacy user without a bot. Delivery reconciles by user ID.
            "bot_id": user.bot_id if user.bot_id is not None else 0,
            "user_id": user.id,
            "email": email,
            "created_at": now,
        }
        for (node_id,) in db.query(Node.id).order_by(Node.id)
    ]
    if not values:
        return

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


def _ready(node_id):
    from app.xray.operations import _get_ready_nodes

    node = xray.nodes.get(node_id)
    return node is not None and any(item is node for item in _get_ready_nodes())


def drain_node(node_id: int, session_factory=GetDB) -> bool:
    """Deliver a bounded batch. False leaves work for another attempt."""
    from app.services.bot_access import project_user_access
    from app.xray.operations import _node_operation_lock, get_node_scheduler, restart_node

    if not _ready(node_id):
        return False
    node = xray.nodes[node_id]
    with session_factory() as db:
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
    return not any_failed and len(pending) < _BATCH


def schedule_node(node_id: int) -> None:
    def run(_targets, _full):
        # A disconnected node will be scheduled again by the reconnect hook.
        if not _ready(node_id):
            return set()
        return set() if drain_node(node_id) else {node_id}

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
