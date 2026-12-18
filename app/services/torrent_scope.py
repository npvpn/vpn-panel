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


def next_apply(desired, actual, dependencies):
    return [
        node
        for node, rev in desired.items()
        if node in actual
        and actual[node] != rev
        and all(peer in desired and actual.get(peer) == desired[peer] for peer in dependencies.get(node, ()))
    ]


def conflicts(targets):
    owners = {}
    for host_id, pairs in targets.items():
        for pair in pairs:
            owners.setdefault(pair, set()).add(host_id)
    return [(n, tag, sorted(ids)) for (n, tag), ids in owners.items() if len(ids) > 1]
