"""Authenticated REST polling, independent of the legacy tblocker webhook."""

from datetime import UTC, datetime
from functools import partial

from app import logger, scheduler, xray
from app.db import GetDB
from app.db.models import Node
from app.models.node import NodeStatus
from app.services.panel_settings import get_panel_settings
from app.services.torrent_delivery import receive
from app.services.torrent_enforcement import reconcile
from app.services.torrent_projection import provision, snapshot, topology
from app.services.torrent_scope import next_apply, rollout_revision
from app.xray.operations import restart_node
from app.xray.torrent_hot import needs_reconcile, sync


def poll():
    now = datetime.now(UTC).replace(tzinfo=None)
    reconcile(GetDB, now)
    with GetDB() as db:
        settings = get_panel_settings(db)
        enabled = bool(settings.get("torrent_enabled"))
        dependencies, desired = {}, {}
        if enabled:
            provision(db)
            db.commit()
            _, _, _, dependencies, desired = snapshot(db)
        pollable = {
            nid
            for (nid,) in db.query(Node.id).filter(
                Node.status == NodeStatus.connected,
                Node.deletion_pending.is_(False),
                Node.config_apply_pending.is_(False),
            )
        }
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
    if not enabled:
        if polled:
            # Switch entries back to shared credentials before removing exit accounts.
            with GetDB() as db:
                _, routes = topology(db)
            entries = {entry[0] for _, entry, _ in routes.values()}
            waiting = {peer for _, entry, ends in routes.values() if entry[0] in draining for peer, _ in ends}
            for nid in sorted(polled.keys() - waiting, key=lambda n: (n not in entries, n)):
                if xray.nodes.get(nid) is polled[nid] and not getattr(polled[nid], "_superseded", False):
                    restart_node(nid, manual=False)
                    break
        return
    # Confirm exit clients from the authenticated process before allowing
    # an entry to switch. Schedule at most one restart per poll.
    for nid, reported in actual.items():
        if needs_reconcile(reported) and xray.nodes.get(nid) is polled[nid]:
            restart_node(nid, manual=False)
            return
    for node_id in next_apply(desired, actual, dependencies):
        if xray.nodes.get(node_id) is not polled[node_id] or getattr(polled[node_id], "_superseded", False):
            continue
        revision = rollout_revision(node_id, desired, actual, dependencies)
        # Subscriber changes alone must never bounce a shared process.
        if actual[node_id] and actual[node_id].partition(".")[0] == desired[node_id].partition(".")[0]:
            if node_id in hot:
                try:
                    sync(GetDB, node_id, *hot[node_id], actual[node_id], revision)
                except Exception:
                    logger.exception("Hot cascade update failed node=%s", node_id)
            else:
                logger.warning("Missing hot cascade support node=%s", node_id)
            continue
        restart_node(node_id, manual=False)
        break
    reconcile(GetDB, datetime.now(UTC).replace(tzinfo=None))


scheduler.add_job(poll, "interval", seconds=10, coalesce=True, max_instances=1)
