"""Authenticated REST polling, independent of the legacy tblocker webhook."""

from datetime import UTC, datetime
from functools import partial
from time import monotonic

from app import logger, scheduler, xray
from app.db import GetDB
from app.db.models import Node
from app.models.node import NodeStatus
from app.services.panel_settings import get_panel_settings
from app.services.torrent_delivery import receive
from app.services.torrent_enforcement import reconcile
from app.services.torrent_plan import reset_plan, rollout_plan
from app.services.torrent_projection import topology
from app.services.torrent_scope import next_apply, rollout_revision
from app.xray.operations import restart_node
from app.xray.torrent_hot import needs_reconcile, sync

# Never apply a report that could contain a temporary .reconcile marker.
_epoch = object()


def _pollable(db):
    return {
        nid
        for (nid,) in db.query(Node.id).filter(
            Node.status == NodeStatus.connected,
            Node.deletion_pending.is_(False),
            Node.config_apply_pending.is_(False),
        )
    }


def poll():
    epoch = _epoch
    with GetDB() as db:
        enabled = bool(get_panel_settings(db).get("torrent_enabled"))
        pollable = _pollable(db)
    sessions = {}
    actual = {}
    polled = {}
    hot = {}
    draining = set()
    for node_id, node in list(xray.nodes.items()):
        session = getattr(node, "_session_id", None)
        if (
            node_id not in pollable
            or getattr(node, "_superseded", False)
            or not session
            or not hasattr(node, "pilot_request")
        ):
            node.torrent_revision = None
            continue
        if not enabled and getattr(node, "torrent_idle_session", None) == session:
            continue
        node.torrent_idle_session = None
        try:
            request = partial(node.pilot_request, session)
            capabilities = request("/").get("capabilities", {})
            if (
                capabilities.get("torrent_events") != 1
                or xray.nodes.get(node_id) is not node
                or getattr(node, "_superseded", False)
            ):
                node.torrent_revision = None
                if not enabled and capabilities.get("torrent_events") != 1:
                    node.torrent_idle_session = session
                continue
            control = {"collect": enabled} if capabilities.get("torrent_control") == 1 else {}
            response = request("/torrent-events", **control)
            revision = receive(GetDB, node_id, request, datetime.now(UTC).replace(tzinfo=None), response=response)
            if xray.nodes.get(node_id) is not node or node._session_id != session:
                continue
            sessions[node_id] = session
            node.torrent_source = response.get("source_status", "unknown")
            node.torrent_backlog = bool(response.get("backlog"))
            if not enabled:
                node.torrent_revision = None
                if not response.get("generation") and not revision:
                    node.torrent_idle_session = session
                elif node.torrent_backlog:
                    draining.add(node_id)
                else:
                    polled[node_id] = node
                continue
            node.torrent_revision = revision
            polled[node_id] = node
            actual[node_id] = node.torrent_revision
            if capabilities.get("torrent_hot") == 1:
                hot[node_id] = (node, session)
        except Exception:
            node.torrent_revision = None
            logger.exception("Torrent event polling failed node=%s", node_id)
    if epoch is not None and epoch is _epoch:
        scheduler.add_job(
            synchronize,
            args=(epoch, enabled, sessions, polled, actual, hot, draining),
            id="torrent-rollout",
            replace_existing=True,
            max_instances=1,
            misfire_grace_time=10,
        )


def synchronize(epoch, enabled, sessions, polled, actual, hot, draining):
    global _epoch
    if epoch is not _epoch:
        return
    _epoch = None
    if not enabled:
        reset_plan()
    try:
        _apply(enabled, sessions, polled, actual, hot, draining)
    finally:
        # A concurrent poll may have observed an intermediate .reconcile marker.
        _epoch = object()


def _sync_hot(node_id, node, session, actual, target):
    # Only slow retries of this snapshot. Polling, enforcement and reconciliation must stay live.
    key = (session, actual, target)
    retry = getattr(node, "_torrent_retry", None)
    delay = 10
    if retry and retry[0] == key:
        if monotonic() < retry[1]:
            return
        delay = min(60, retry[2] * 2)
    try:
        sync(GetDB, node_id, node, session, actual, target)
    except Exception:
        node._torrent_retry = (key, monotonic() + delay, delay)
        logger.exception("Hot cascade update failed node=%s retry_after_s=%s", node_id, delay)
    else:
        node._torrent_retry = None


def _apply(enabled, sessions, polled, actual, hot, draining):
    def current(nid):
        node = polled[nid]
        return (
            xray.nodes.get(nid) is node
            and node._session_id == sessions[nid]
            and not getattr(node, "_superseded", False)
            and getattr(node, "torrent_revision", None) == actual.get(nid)
        )

    if not all(current(nid) for nid in polled):
        return
    with GetDB() as db:
        if bool(get_panel_settings(db).get("torrent_enabled")) != enabled:
            return
        if not polled.keys() <= _pollable(db):
            return
        if enabled:
            dependencies, desired = rollout_plan(db, actual)

    if not enabled:
        if polled:
            # Switch entries back to shared credentials before removing exit accounts.
            with GetDB() as db:
                _, routes = topology(db)
            entries = {entry[0] for _, entry, _ in routes.values()}
            waiting = {peer for _, entry, ends in routes.values() if entry[0] in draining for peer, _ in ends}
            for nid in sorted(polled.keys() - waiting, key=lambda n: (n not in entries, n)):
                if current(nid):
                    restart_node(nid, manual=False)
                    break
        return
    # Confirm exit clients from the authenticated process before allowing
    # an entry to switch. Schedule at most one restart per poll.
    for nid, reported in actual.items():
        if needs_reconcile(reported) and current(nid):
            restart_node(nid, manual=False)
            return
    for node_id in next_apply(desired, actual, dependencies):
        if not current(node_id) or any(not current(n) for n in dependencies.get(node_id, ()) if n in polled):
            continue
        revision = rollout_revision(node_id, desired, actual, dependencies)
        # Subscriber changes alone must never bounce a shared process.
        if actual[node_id] and actual[node_id].partition(".")[0] == desired[node_id].partition(".")[0]:
            if node_id in hot:
                _sync_hot(node_id, *hot[node_id], actual[node_id], revision)
            else:
                logger.warning("Missing hot cascade support node=%s", node_id)
            continue
        restart_node(node_id, manual=False)
        break


def enforce():
    reconcile(GetDB, datetime.now(UTC).replace(tzinfo=None))


scheduler.add_job(poll, "interval", seconds=10, coalesce=True, max_instances=1)
scheduler.add_job(enforce, "interval", seconds=3, coalesce=True, max_instances=1)
