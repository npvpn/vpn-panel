"""Stable service identities for explicitly bound hosts and their Xray routes."""

import json
from hashlib import sha256
from uuid import uuid4

from app.db.models import CascadeRoute, ProxyHost, TorrentIdentity, TorrentRestriction, User
from app.services.torrent_scope import location_targets, resolve_scope


def digest(value):
    return sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def topology(db):
    hosts = db.query(ProxyHost).all()
    targets = location_targets(hosts)
    legacy = {}
    for row in db.query(CascadeRoute):
        legacy.setdefault((row.entry_node_id, row.entry_inbound_tag), set()).add(
            (row.exit_node_id, row.cascade_inbound_tag)
        )
    routes = {}
    for host in hosts:
        for entry in targets.get(host.id, []):
            try:
                resolve_scope(targets, *entry)
            except ValueError:
                continue
            managed = host.managed_route
            if managed:
                if managed.mode != "xray" or managed.pending_operation_id:
                    continue
                ends = [(managed.exit_node_id, managed.exit_inbound_tag)]
            else:
                ends = sorted(legacy.get(entry, ()))
            if ends:
                key = digest([host.id, entry, managed.id if managed else None, ends])
                routes[key] = (host.id, entry, ends)
    return targets, routes


def provision(db):
    _, routes = topology(db)
    if not routes:
        return
    existing = set(db.query(TorrentIdentity.route_key, TorrentIdentity.user_id))
    for (uid,) in db.query(User.id).filter(User.status.in_(["active", "on_hold"])):
        for key, (host_id, _, _) in routes.items():
            if (key, uid) not in existing:
                db.add(
                    TorrentIdentity(
                        route_key=key, host_id=host_id, user_id=uid, uuid=str(uuid4()), email="cascade-" + uuid4().hex
                    )
                )


def generation_for(node_id, targets, routes):
    local = {h: sorted(pairs) for h, pairs in targets.items() if any(n == node_id for n, _ in pairs)}
    return digest(
        [
            local,
            sorted(
                key
                for key, (_, entry, ends) in routes.items()
                if entry[0] == node_id or any(n == node_id for n, _ in ends)
            ),
        ]
    )


def snapshot(db):
    targets, routes = topology(db)

    users = {}
    for account, name in (
        db.query(TorrentIdentity, User.username)
        .join(User, User.id == TorrentIdentity.user_id)
        .filter(User.status.in_(["active", "on_hold"]))
        .order_by(TorrentIdentity.user_id)
    ):
        if account.route_key in routes:
            users.setdefault(account.route_key, []).append((f"{account.user_id}.{name}", account))
    signatures = {key: digest([(name, account.email) for name, account in group]) for key, group in users.items()}
    dependencies = {}
    local = {n: {} for pairs in targets.values() for n, _ in pairs}
    for key, (_, (entry, _), ends) in routes.items():
        local[entry][key] = signatures.get(key)
        for node, _ in ends:
            local.setdefault(node, {})[key] = signatures.get(key)
            dependencies.setdefault(entry, set()).add(node)
    desired = {n: generation_for(n, targets, routes) + "." + digest(entries) for n, entries in local.items()}
    return targets, routes, users, dependencies, desired


def project(db, node_id, kwargs, confirmed=None):
    targets, routes, users, dependencies, desired = snapshot(db)
    confirmed = confirmed or {}
    generation = generation_for(node_id, targets, routes)
    ready = all(confirmed.get(peer) == desired[peer] for peer in dependencies.get(node_id, ()))
    kwargs["torrent_generation"] = generation
    kwargs["torrent_revision"] = desired.get(node_id) if ready else None
    for key, (_, (entry, tag), ends) in routes.items():
        group = users.get(key, [])
        for exit_id, exit_tag in ends:
            if node_id == exit_id:
                clients = kwargs.setdefault("cascade_clients", [])
                clients.extend(dict(inbound_tag=exit_tag, uuid=c.uuid, email=c.email) for _, c in group)
        if entry == node_id and ready:
            kwargs.setdefault("personal", {})[tag] = {name: c.uuid for name, c in group}
    return generation


def exclusions(db, node_id):
    from datetime import UTC, datetime

    result = {}
    rows = db.query(TorrentRestriction).filter(
        TorrentRestriction.blocked_until > datetime.now(UTC).replace(tzinfo=None)
    )
    rows = rows.all()
    if not rows:
        return result
    targets, _ = topology(db)
    for row in rows:
        for node, tag in targets.get(row.host_id, []):
            try:
                resolve_scope(targets, node, tag)
            except ValueError:
                continue
            if node == node_id:
                result.setdefault(tag, []).append(row.user_id)
    return result


def options(db, node_id):
    from app import xray
    from app.services.panel_settings import get_panel_settings

    result = {}
    denied = exclusions(db, node_id)
    if denied:
        result["torrent_denied"] = denied
    if get_panel_settings(db).get("torrent_enabled"):
        confirmed = {nid: getattr(n, "torrent_revision", None) for nid, n in list(xray.nodes.items())}
        project(db, node_id, result, confirmed)
    return result


def blocked_pairs(db, user_id):
    from datetime import UTC, datetime

    rows = (
        db.query(TorrentRestriction.host_id)
        .filter(
            TorrentRestriction.user_id == user_id,
            TorrentRestriction.blocked_until > datetime.now(UTC).replace(tzinfo=None),
        )
        .all()
    )
    if not rows:
        return set()
    targets, _ = topology(db)
    return {
        pair
        for (host,) in rows
        for pair in targets.get(host, [])
        if sum(pair in group for group in targets.values()) == 1
    }


def rollout_status(db):
    from app import xray

    _, _, _, dependencies, desired = snapshot(db)
    actual = {nid: getattr(node, "torrent_revision", None) for nid, node in list(xray.nodes.items())}
    return [
        {
            "node": nid,
            "waiting_for": sorted(peer for peer in dependencies.get(nid, ()) if actual.get(peer) != desired[peer]),
            "confirmed": bool(actual.get(nid)),
        }
        for nid, revision in desired.items()
        if actual.get(nid) != revision
    ]
