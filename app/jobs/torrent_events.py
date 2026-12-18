"""Authenticated REST polling, independent of the legacy tblocker webhook."""

from datetime import UTC, datetime
from functools import partial

from app import logger, scheduler, xray
from app.db import GetDB
from app.services.panel_settings import get_panel_settings, torrent_enabled_since
from app.services.torrent_delivery import receive
from app.services.torrent_enforcement import reconcile
from app.services.torrent_projection import provision, snapshot
from app.services.torrent_scope import next_apply
from app.xray.operations import restart_node
from app.xray.torrent_hot import sync


def poll():
    now = datetime.now(UTC).replace(tzinfo=None)
    reconcile(GetDB, now)
    with GetDB() as db:
        settings = get_panel_settings(db)
        if not settings.get("torrent_enabled"):
            return
        since = torrent_enabled_since(db)
        provision(db)
        db.commit()
        _, _, _, dependencies, desired = snapshot(db)
    actual = {}
    hot = {}
    for node_id, node in list(xray.nodes.items()):
        session = getattr(node, "_session_id", None)
        if not session or not hasattr(node, "pilot_request"):
            continue
        try:
            request = partial(node.pilot_request, session)
            capabilities = request("/").get("capabilities", {})
            if capabilities.get("torrent_events") != 1:
                continue
            node.torrent_revision = receive(
                GetDB, node_id, request, datetime.now(UTC).replace(tzinfo=None), settings["torrent_minutes"], since
            )
            actual[node_id] = node.torrent_revision
            if capabilities.get("torrent_hot") == 1:
                hot[node_id] = (node, session)
        except Exception:
            node.torrent_revision = None
            logger.exception("Torrent event polling failed node=%s", node_id)
    # Roll out only one configuration per poll. Re-read the active revision
    # from the authenticated process before allowing an entry to switch.
    for node_id in next_apply(desired, actual, dependencies):
        # Subscriber changes alone must never bounce a shared process.
        if actual[node_id] and actual[node_id].partition(".")[0] == desired[node_id].partition(".")[0]:
            if node_id in hot:
                try:
                    sync(GetDB, node_id, *hot[node_id], actual[node_id], desired[node_id])
                except Exception:
                    logger.exception("Hot cascade update failed node=%s", node_id)
            else:
                logger.warning("Missing hot cascade support node=%s", node_id)
            continue
        restart_node(node_id, manual=False)
        break
    reconcile(GetDB, datetime.now(UTC).replace(tzinfo=None))


scheduler.add_job(poll, "interval", seconds=10, coalesce=True, max_instances=1)
