"""Stable service identities for explicitly bound hosts and their Xray routes."""

import json
from hashlib import sha256
from uuid import uuid4

from app.db.models import CascadeRoute, ProxyHost, TorrentIdentity, TorrentRestriction, User
from app.services.torrent_scope import location_targets, resolve_scope, rollout_revision, waiting_for_exits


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
    for key, (host_id, _, _) in routes.items():
        exists = (
            db.query(TorrentIdentity)
            .filter_by(host_id=host_id, route_key=key)
            .filter(TorrentIdentity.user_id == User.id)
            .exists()
        )
        missing = db.query(User.id).filter(User.status.in_(["active", "on_hold"]), ~exists).all()
        for start in range(0, len(missing), 500):
            # This transaction is already rebuilding the plan. Avoid self-invalidation.
            db.connection().execute(
                TorrentIdentity.__table__.insert(),
                [
                    dict(route_key=key, host_id=host_id, user_id=uid, uuid=str(uuid4()), email="cascade-" + uuid4().hex)
                    for (uid,) in missing[start : start + 500]
                ],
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
    if routes:
        accounts = (
            db.query(
                TorrentIdentity.route_key,
                TorrentIdentity.user_id,
                TorrentIdentity.uuid,
                TorrentIdentity.email,
                User.username,
            )
            .join(User, User.id == TorrentIdentity.user_id)
            .filter(User.status.in_(["active", "on_hold"]), TorrentIdentity.route_key.in_(routes.keys()))
            .order_by(TorrentIdentity.user_id)
        )
        for account in accounts:
            users.setdefault(account.route_key, []).append((f"{account.user_id}.{account.username}", account))
    entry_signatures = {key: digest([(name, c.uuid) for name, c in group]) for key, group in users.items()}
    exit_signatures = {key: digest([(c.email, c.uuid) for _, c in group]) for key, group in users.items()}
    dependencies = {}
    entries = {n: {} for pairs in targets.values() for n, _ in pairs}
    clients = {}
    for key, (_, (entry, _), ends) in routes.items():
        entries[entry][key] = entry_signatures.get(key)
        for node, _ in ends:
            clients.setdefault(node, {})[key] = exit_signatures.get(key)
            if entry != node:
                dependencies.setdefault(entry, set()).add(node)
    # Keep topology, exit clients, and entry routing independently comparable.
    # A missing exit digest means this node has no exit clients to stage.
    desired = {
        n: f"{generation_for(n, targets, routes)}.{digest(clients[n]) if n in clients else ''}.{digest(entries.get(n, {}))}"
        for n in sorted(entries.keys() | clients.keys())
    }
    return targets, routes, users, dependencies, desired


def project(db, node_id, kwargs, confirmed=None):
    targets, routes, users, dependencies, desired = snapshot(db)
    confirmed = confirmed or {}
    generation = generation_for(node_id, targets, routes)
    revision = rollout_revision(node_id, desired, confirmed, dependencies)
    ready = revision == desired.get(node_id)
    kwargs["torrent_generation"] = generation
    kwargs["torrent_revision"] = revision
    for key, (_, (entry, tag), ends) in routes.items():
        group = users.get(key, [])
        for exit_id, exit_tag in ends:
            if node_id == exit_id:
                clients = kwargs.setdefault("cascade_clients", [])
                clients.extend(dict(inbound_tag=exit_tag, uuid=c.uuid, email=c.email) for _, c in group)
        if entry == node_id:
            # Start with a deny rule while waiting for the remote accounts.
            # Hot exit-only updates keep the running rules intact.
            kwargs.setdefault("personal", {})[tag] = {name: c.uuid for name, c in group} if ready else {}
    return generation


def _denied_pairs(row, targets):
    # A new overlap must not silently restore a previously blocked credential.
    retained = set(map(tuple, row.targets))
    for pair in targets.get(row.host_id, []):
        if pair not in retained:
            try:
                resolve_scope(targets, *pair)
            except ValueError:
                continue
        yield pair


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
        for node, tag in _denied_pairs(row, targets):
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
        db.query(TorrentRestriction)
        .filter(
            TorrentRestriction.user_id == user_id,
            TorrentRestriction.blocked_until > datetime.now(UTC).replace(tzinfo=None),
        )
        .all()
    )
    if not rows:
        return set()
    targets, _ = topology(db)
    return {pair for row in rows for pair in _denied_pairs(row, targets)}


def rollout_status(db):
    from app import xray

    _, _, _, dependencies, desired = snapshot(db)
    actual = {nid: getattr(node, "torrent_revision", None) for nid, node in list(xray.nodes.items())}
    pending = []
    for nid, revision in desired.items():
        node = xray.nodes.get(nid)
        source = getattr(node, "torrent_source", "unknown") if actual.get(nid) else None
        backlog = bool(getattr(node, "torrent_backlog", False))
        if actual.get(nid) == revision and source == "ready" and not backlog:
            continue
        pending.append(
            {
                "node": nid,
                "waiting_for": sorted(waiting_for_exits(nid, desired, actual, dependencies)),
                "confirmed": bool(actual.get(nid)) and source == "ready" and not backlog,
                "source": source,
                "backlog": backlog,
                "current": actual.get(nid) == revision,
            }
        )
    return pending
