"""Reconcile confirmed per-inbound access with the persisted restriction."""

import time
from contextlib import ExitStack
from datetime import UTC, datetime

from app import logger, xray
from app.db.models import Node, NodeUserBlock, TorrentRestriction, User
from app.models.node import NodeStatus
from app.services.torrent_projection import generation_for, topology
from app.services.torrent_scope import resolve_scope
from app.services.user_delivery_lock import delivery_lock
from xray_api.exceptions import TagNotFoundError


def _utcnow():
    return datetime.now(UTC).replace(tzinfo=None)


def _snapshot(db, uid, host, now):
    from app.xray.operations import user_projection

    row = db.get(TorrentRestriction, (uid, host))
    user = db.get(User, uid)
    if not row or not user:
        return None
    targets, routes = topology(db)
    current = set(targets.get(host, []))
    previous = set(map(tuple, row.targets))
    # Older restrictions may still refer to a permanently deleted node.
    former_nodes = {n for n, _ in previous} - {n for n, _ in current}
    if former_nodes:
        existing = {n for (n,) in db.query(Node.id).filter(Node.id.in_(former_nodes))}
        previous = {pair for pair in previous if pair[0] not in former_nodes or pair[0] in existing}
    block = row.blocked_until > now
    projection = user_projection(user)
    commands = {}
    for pair in current | previous:
        node_id, tag = pair
        if block and pair in current and resolve_scope(targets, node_id, tag) != host:
            raise ValueError("route conflict")
        limited = db.query(NodeUserBlock).filter_by(user_id=uid, node_id=node_id).first()
        other = any(
            pair in targets.get(h, [])
            for (h,) in db.query(TorrentRestriction.host_id).filter(
                TorrentRestriction.user_id == uid,
                TorrentRestriction.host_id != host,
                TorrentRestriction.blocked_until > now,
            )
        )
        commands[pair] = None if limited or other or (block and pair in current) else projection.accounts.get(tag)
    generations = {n: generation_for(n, targets, routes) for n, _ in current}
    return row.revision, projection.email, commands, sorted(current), block, generations, row.blocked_until, row.state


def _probe(node, generation):
    session = getattr(node, "_session_id", None)
    if not session or not hasattr(node, "pilot_request"):
        return None
    if node.pilot_request(session, "/").get("capabilities", {}).get("torrent_disconnect") != 1:
        return None
    instance = node.pilot_request(session, "/torrent-disconnect", generation=generation)["instance"]
    if not instance:
        raise ValueError("Missing Xray process instance")
    return node, session, instance


def _disconnect(probes, snapshot, sessions, uid, host, now):
    _, email, _, current, _, generations, until, state = snapshot
    partial = not current
    retry = failed = False
    for node_id, tag in current:
        if node_id not in probes:
            failed = True
            continue
        if probes[node_id] is None:
            partial = True
            continue
        node, session, instance = probes[node_id]
        with sessions() as db:
            # A timed out HTTP request can still be active on the node. Persist
            # its maximum lifetime before issuing it, including across worker restarts.
            row = db.get(TorrentRestriction, (uid, host), with_for_update=True, populate_existing=True)
            if not row or _snapshot(db, uid, host, now) != snapshot:
                return "pending"
            deadline = min(time.time() + 4, until.replace(tzinfo=UTC).timestamp())
            if deadline <= time.time():
                return "pending"
            row.disconnect_until = max(row.disconnect_until or 0, int(deadline) + 1)
            db.commit()
        try:
            if xray.nodes.get(node_id) is not node or getattr(node, "_superseded", False):
                raise RuntimeError("Node changed")
            result = node.pilot_request(
                session,
                "/torrent-disconnect",
                generation=generations[node_id],
                instance=instance,
                inbound_tag=tag,
                email=email,
                deadline=deadline,
            )
            if type(result["partial"]) is not bool or any(
                type(result[k]) is not int or result[k] < 0 for k in ("closed", "remaining")
            ):
                raise ValueError("Invalid disconnect report")
            logger.info(
                "Torrent TCP user=%s host=%s node=%s closed=%s remaining=%s partial=%s reasons=%r",
                uid,
                host,
                node_id,
                result["closed"],
                result["remaining"],
                result["partial"],
                result.get("reasons", []),
            )
            partial |= result["partial"]
            retry |= bool(result["closed"] or (result["remaining"] and not result["partial"]))
        except Exception:
            logger.exception("Could not verify TCP disconnect user=%s host=%s node=%s", uid, host, node_id)
            failed = True
    if failed:
        return "retry"
    if not any(probes.values()):
        return "partial"
    if retry or state not in ("verifying", "verify_partial"):
        return "verify_partial" if partial else "verifying"
    return "partial" if partial else "applied"


def _apply(sessions, uid, host, now, locked_nodes):
    from app.xray.operations import _project_inbound_strict

    for _ in range(3):
        with sessions() as db:
            row = db.get(TorrentRestriction, (uid, host), with_for_update=True, populate_existing=True)
            if not row:
                return
            now = max(now, _utcnow())
            snapshot = _snapshot(db, uid, host, now)
            if snapshot is None:
                return
            revision, email, commands, current, block, generations, _, _ = snapshot
            if any(node_id not in locked_nodes for node_id, _ in commands):
                # Topology changed while waiting. Retry with the new lock set next poll.
                return
            if block and set(current) - set(map(tuple, row.targets)):
                # Persist the recovery obligation before removing any account.
                row.targets = sorted(commands)
                row.state = "pending"
                row.revision += 1
                db.commit()
                continue
            enabled = {
                nid
                for (nid,) in db.query(Node.id).filter(
                    Node.id.in_(locked_nodes),
                    Node.status != NodeStatus.disabled,
                    Node.deletion_pending.is_(False),
                    Node.config_apply_pending.is_(False),
                )
            }
        probes = {}
        incomplete = False
        retired = set()
        for (node_id, tag), account in commands.items():
            if node_id not in enabled:
                incomplete = True
                continue
            node = xray.nodes.get(node_id)
            if node is None or getattr(node, "_superseded", False):
                logger.warning("Unavailable torrent target user=%s host=%s node=%s", uid, host, node_id)
                incomplete = True
                continue
            if block and (node_id, tag) in current:
                try:
                    probes[node_id] = _probe(node, generations[node_id])
                except Exception:
                    logger.exception("Could not identify Xray instance node=%s", node_id)
            try:
                _project_inbound_strict(node.api, tag, email, account)
            except Exception as exc:
                if (
                    isinstance(exc, TagNotFoundError)
                    and exc.tag == tag
                    and (node_id, tag) not in current
                    and xray.nodes.get(node_id) is node
                    and not getattr(node, "_superseded", False)
                ):
                    retired.add((node_id, tag))
                    continue
                logger.exception("Could not project torrent access user=%s host=%s node=%s", uid, host, node_id)
                probes.pop(node_id, None)
                incomplete = True
        outcome = _disconnect(probes, snapshot, sessions, uid, host, now) if block else "released"
        if incomplete:
            # Retry unresolved targets, excluding former tags confirmed absent by Xray.
            outcome = "pending"
        with sessions() as db:
            fresh = _snapshot(db, uid, host, now)
            if fresh == snapshot:
                changed = (
                    db.query(TorrentRestriction)
                    .filter_by(user_id=uid, host_id=host, revision=revision)
                    .update({"state": outcome, "targets": sorted(commands.keys() - retired) if incomplete else current})
                )
                db.commit()
                if changed and outcome != snapshot[-1] and outcome in ("applied", "released", "partial"):
                    logger.info(
                        "Torrent restriction %s user=%s host=%s entry_nodes=%s",
                        outcome,
                        uid,
                        host,
                        sorted({n for n, _ in current}),
                    )
                return
        if not fresh or fresh[1] != email:
            for node_id, tag in commands:
                if (
                    node_id in enabled
                    and node_id in xray.nodes
                    and not getattr(xray.nodes[node_id], "_superseded", False)
                ):
                    _project_inbound_strict(xray.nodes[node_id].api, tag, email, None)
    raise RuntimeError("changed user projection")


def reconcile(sessions, now):
    from app.xray.operations import _node_operation_lock

    with sessions() as db:
        rows = db.query(TorrentRestriction).filter(TorrentRestriction.state != "released").all()
        if not rows:
            return
        targets, _ = topology(db)
        keys = [
            (r.user_id, r.host_id, {n for n, _ in [*r.targets, *targets.get(r.host_id, [])]})
            for r in rows
            if r.state not in ("applied", "partial")
            or r.blocked_until <= now
            or set(targets.get(r.host_id, [])) != set(map(tuple, r.targets))
        ]
    for uid, host, nodes in keys:
        try:
            # Same order as bot_access_delivery: node before user, with stable multi-node order.
            with ExitStack() as locks:
                for node_id in sorted(nodes):
                    locks.enter_context(_node_operation_lock(node_id))
                locks.enter_context(delivery_lock(uid))
                _apply(sessions, uid, host, now, nodes)
        except Exception:
            logger.exception("Could not reconcile torrent restriction user=%s host=%s", uid, host)
