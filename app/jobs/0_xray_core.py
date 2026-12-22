import time
import traceback

from app import app, logger, scheduler, xray
from app.db import GetDB, crud
from app.models.node import NodeStatus
from app.utils.malloc_trim import trim_malloc
from app.xray.node import NodeAPIError
from config import (
    JOB_CORE_HEALTH_CHECK_INTERVAL,
    XRAY_NODE_API_FAILURES_BEFORE_RESTART,
    XRAY_NODE_API_RESTART_COOLDOWN,
    XRAY_NODE_CONNECT_STALE_TIMEOUT,
    XRAY_NODE_ERROR_RECONNECT_INTERVAL,
    XRAY_NODE_MAX_CONCURRENT_CONNECTS,
)
from xray_api import exc as xray_exc

_error_reconnect_last: dict[int, float] = {}
_api_failures: dict[int, int] = {}
_api_restart_last: dict[int, float] = {}


def _should_force_reconnect(node_id: int, status: NodeStatus, now: float) -> bool:
    if status == NodeStatus.connecting:
        # Soft-defer leaves connecting without an active lock; escalate by DB age.
        age = xray.operations.connecting_age_seconds(node_id)
        return age is not None and age >= XRAY_NODE_CONNECT_STALE_TIMEOUT
    if status != NodeStatus.error:
        return False
    last_attempt = _error_reconnect_last.get(node_id, 0)
    if now - last_attempt >= XRAY_NODE_ERROR_RECONNECT_INTERVAL:
        _error_reconnect_last[node_id] = now
        return True
    return False


def _needs_recovery(node):
    # A failed administrative STOP retains the endpoint for a manual retry.
    # Saving settings clears message. An interrupted first attempt still recovers.
    return node.status != NodeStatus.disabled or getattr(node, "message", None) is None


def _start_api_cooldown(node_id: int, now: float) -> None:
    """Операция на ноде могла перезапустить Xray: счёт неудач и пауза идут заново."""
    _api_failures.pop(node_id, None)
    _api_restart_last[node_id] = now


def _silent_api_needs_restart(node_id: int, now: float) -> bool:
    """Xray запущен, но API не ответил: занят или завис? Рестарт рвёт всех клиентов."""
    if now - _api_restart_last.get(node_id, 0) < XRAY_NODE_API_RESTART_COOLDOWN:
        return False
    _api_failures[node_id] = _api_failures.get(node_id, 0) + 1
    return _api_failures[node_id] >= XRAY_NODE_API_FAILURES_BEFORE_RESTART


def _recover_pending_nodes(node_ids, *, deleting=False):
    for node_id in node_ids:
        try:
            if deleting:
                xray.operations.delete_node(node_id, recover=True)
            else:
                xray.operations.apply_node(node_id, recover=True)
        except Exception:
            # Durable pending remains available for the next tick. One failed
            # admission must not abort other nodes or startup job registration.
            logger.exception("Failed to recover pending node settings: node_id=%s", node_id)


def core_health_check():
    now = time.time()

    # Возвращаем уже освобождённые арены прошлых работ. Snapshot активной
    # команды живёт до её реального завершения, а не до следующего health tick.
    trim_malloc()

    # main core
    if not xray.core.started:
        xray.core.restart(only_if_stopped=True)

    with GetDB() as db:
        dbnodes = crud.get_nodes(db=db, enabled=True, include_pending=True)

    _recover_pending_nodes((node.id for node in dbnodes if node.deletion_pending), deleting=True)
    _recover_pending_nodes(
        node.id
        for node in dbnodes
        if node.config_apply_pending is True and not node.deletion_pending and _needs_recovery(node)
    )
    reconnects_scheduled = 0
    max_reconnects = max(1, XRAY_NODE_MAX_CONCURRENT_CONNECTS)

    for dbnode in dbnodes:
        node_id = dbnode.id
        if dbnode.status == NodeStatus.disabled or dbnode.deletion_pending or dbnode.config_apply_pending is True:
            continue

        node = xray.nodes.get(node_id)
        if node is None:
            if reconnects_scheduled < max_reconnects:
                xray.operations.connect_node(node_id)
                reconnects_scheduled += 1
            continue

        if dbnode.status == NodeStatus.connected:
            if xray.operations.is_connect_in_progress(node_id):
                _start_api_cooldown(node_id, now)
                continue

            if not node.connected:
                _start_api_cooldown(node_id, now)
                # Soft reconnect: try_restore / start without /connect when session is kept
                # across a transient ping failure (avoids node takeover + Xray stop).
                if reconnects_scheduled >= max_reconnects:
                    continue
                logger.debug(
                    f"[health] node_id={node_id} ({dbnode.name}): DB=connected but ping failed → "
                    f"schedule SOFT connect_node(force=False)"
                )
                xray.operations.connect_node(node_id)
                reconnects_scheduled += 1
                continue

            try:
                # Must hit the node REST API (GET /), not cached _started — ping alone
                # does not prove Xray is running (e.g. OOM killed the core).
                xray_started = node.started
                if xray_started:
                    node.api.get_sys_stats(timeout=2)
            except (ConnectionError, NodeAPIError, xray_exc.XrayError) as exc:
                if not _silent_api_needs_restart(node_id, now):
                    if _api_failures.get(node_id) == 1:
                        logger.warning(
                            f"[health] node_id={node_id} ({dbnode.name}): API silent "
                            f"({type(exc).__name__}: {exc}) → wait, no restart"
                        )
                    continue
                reason = (
                    f"API silent {XRAY_NODE_API_FAILURES_BEFORE_RESTART} checks in a row ({type(exc).__name__}: {exc})"
                )
            else:
                failures = _api_failures.pop(node_id, 0)
                if xray_started:
                    if failures:
                        logger.info(
                            f"[health] node_id={node_id} ({dbnode.name}): API answers again "
                            f"after {failures} failed checks, no restart"
                        )
                    continue
                reason = "Xray core is not started on node"

            logger.warning(f"[health] node_id={node_id} ({dbnode.name}): {reason} → restart Xray")
            _start_api_cooldown(node_id, now)
            xray.operations.restart_node(node_id, manual=False)
            continue

        _start_api_cooldown(node_id, now)
        if dbnode.status not in (NodeStatus.error, NodeStatus.connecting):
            continue

        if reconnects_scheduled >= max_reconnects:
            break

        force = _should_force_reconnect(node_id, dbnode.status, now)

        # Neither queued nor running work can be replaced by elapsed stale age.
        if xray.operations.is_connect_in_progress(node_id):
            continue

        logger.debug(
            f"[health] node_id={node_id} ({dbnode.name}): status={dbnode.status.value} → "
            f"schedule {'HARD' if force else 'SOFT'} connect_node(force={force})"
        )
        xray.operations.connect_node(node_id, force=force)
        reconnects_scheduled += 1


@app.on_event("startup")
def start_core():
    logger.info("Generating Xray core config")

    start_time = time.time()
    config = xray.config.include_db_users()
    logger.info(f"Xray core config generated in {(time.time() - start_time):.2f} seconds")

    with GetDB() as db:
        xray.operations.refresh_master_inbounds(db)

    # main core
    logger.info("Starting main Xray core")
    try:
        xray.core.start(config)
    except Exception:
        traceback.print_exc()

    # nodes' core
    logger.info("Starting nodes Xray core")
    with GetDB() as db:
        dbnodes = crud.get_nodes(db=db, enabled=True, include_pending=True)
        node_ids = []
        pending_ids = []
        deleting_ids = []
        for dbnode in dbnodes:
            if dbnode.deletion_pending:
                deleting_ids.append(dbnode.id)
            elif dbnode.config_apply_pending is True:
                if _needs_recovery(dbnode):
                    pending_ids.append(dbnode.id)
            elif dbnode.status != NodeStatus.disabled:
                node_ids.append(dbnode.id)
                crud.update_node_status(db, dbnode, NodeStatus.connecting)

    _recover_pending_nodes(deleting_ids, deleting=True)
    _recover_pending_nodes(pending_ids)
    xray.operations.connect_nodes(node_ids)

    scheduler.add_job(
        core_health_check, "interval", seconds=JOB_CORE_HEALTH_CHECK_INTERVAL, coalesce=True, max_instances=1
    )


@app.on_event("shutdown")
def app_shutdown():
    logger.info("Stopping main Xray core")
    xray.core.stop()
    xray.operations.release_remote_nodes()
