"""Ручное сохранение настроек и приём команд управления нодой."""

from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime

from app import xray
from app.db import Session, crud
from app.db.models import Node
from app.models.node import NodeDeletionPendingError, NodeModify, NodeNotFoundError, NodeStatus
from app.utils.usage_runtime import usage_state
from app.xray.node_operations import NodeBusyError, NodeOperationScheduler


def _retire_transport(node_id: int) -> None:
    transport = xray.nodes.get(node_id)
    if transport is not None:
        vars(transport)["_superseded"] = True


@contextmanager
def _save_apply(db: Session, node_id: int, scheduler: NodeOperationScheduler):
    # The caller holds metadata through commit, admission and any response read.
    with scheduler.edit(node_id), usage_state.edit(node_id):
        yield
        db.commit()
        _retire_transport(node_id)
    xray.operations.apply_node(node_id, accounting=usage_state)


def modify_node(db: Session, dbnode: Node, modified_node: NodeModify, schedule: Callable[..., None]) -> Node:
    node_id = int(dbnode.id)
    scheduler = xray.operations.get_node_scheduler()
    with scheduler.metadata(node_id):
        with _save_apply(db, node_id, scheduler):
            updated = crud.update_node(db, dbnode, modified_node, commit=False)
        db.refresh(updated)
    return updated


def reconnect_node(db: Session, node_id: int) -> None:
    scheduler = xray.operations.get_node_scheduler()
    with scheduler.metadata(node_id), _save_apply(db, node_id, scheduler):
        current = db.get(Node, node_id, populate_existing=True, with_for_update=True)
        if current is None:
            raise NodeNotFoundError()
        if current.deletion_pending:
            raise NodeDeletionPendingError()
        if current.status == NodeStatus.disabled:
            raise NodeBusyError("Сначала включите ноду")
        crud.prepare_node_apply(current)
        current.status = NodeStatus.connecting
        current.last_status_change = datetime.utcnow()
        current.message = None


def remove_node(db: Session, dbnode: Node) -> bool:
    node_id = int(dbnode.id)
    scheduler = xray.operations.get_node_scheduler()
    with scheduler.metadata(node_id):
        current = db.get(Node, node_id, populate_existing=True, with_for_update=True)
        if current is None:
            return False
        if current.deletion_pending:
            # Release the row lock before waking the executor.
            db.commit()
        else:
            scheduler.check_mutation_idle(node_id)
            crud.get_removable_routes(db, node_id)
            with usage_state.edit(node_id):
                current.deletion_pending = True
                current.config_apply_pending = False
                current.status = NodeStatus.disabled
                current.message = None
                db.commit()
                _retire_transport(node_id)
        xray.operations.delete_node(node_id, accounting=usage_state)
        return True
