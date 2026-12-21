"""Resolve a location only when every credential it uses is exclusive to that host."""

from app.xray.host_addresses import resolve_host_node_ids


def location_targets(hosts):
    targets = {}
    for host in hosts:
        route = host.managed_route
        if host.is_disabled or (route and not route.enabled):
            continue
        if route:
            endpoint = (
                (route.exit_node_id, route.exit_inbound_tag)
                if route.mode == "haproxy"
                else (route.entry_node_id, route.entry_inbound_tag)
            )
            targets[host.id] = [endpoint]
        else:
            targets[host.id] = [(node, host.inbound_tag) for node in resolve_host_node_ids(host)]
    return targets


def resolve_scope(targets, node_id, inbound):
    candidates = [host for host, pairs in targets.items() if (node_id, inbound) in pairs]
    if len(candidates) != 1:
        raise ValueError("unresolved or shared location")
    host = candidates[0]
    if any(set(targets[host]).intersection(pairs) for other, pairs in targets.items() if other != host):
        raise ValueError("shared alternative route")
    return host


def exit_revision(revision: str | None) -> str | None:
    """Revision that confirms only the exit clients for this generation."""
    if not revision:
        return None
    generation, _, suffix = revision.partition(".")
    clients, separator, _ = suffix.partition(".")
    if clients and separator:
        return f"{generation}.{clients}.pending"
    return None


def waiting_for_exits(node, desired, actual, dependencies):
    waiting = []
    for peer in dependencies.get(node, ()):
        expected = desired.get(peer)
        reported = actual.get(peer)
        staged = exit_revision(expected)
        if expected and (reported == expected or (staged and exit_revision(reported) == staged)):
            continue
        waiting.append(peer)
    return waiting


def rollout_revision(node, desired, actual, dependencies):
    revision = desired.get(node)
    if waiting_for_exits(node, desired, actual, dependencies):
        return exit_revision(revision)
    return revision


def next_apply(desired, actual, dependencies):
    ready = []
    for node, revision in desired.items():
        if node not in actual or actual[node] == revision:
            continue
        target = rollout_revision(node, desired, actual, dependencies)
        # A previous full revision can already confirm the desired exit clients.
        if target and (target == revision or exit_revision(actual[node]) != target):
            ready.append(node)
    return ready


def conflicts(targets):
    owners = {}
    for host_id, pairs in targets.items():
        for pair in pairs:
            owners.setdefault(pair, set()).add(host_id)
    return [(n, tag, sorted(ids)) for (n, tag), ids in owners.items() if len(ids) > 1]
