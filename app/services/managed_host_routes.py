"""Public subscription endpoint and VPN profile for a confirmed inbound route."""

from ipaddress import ip_address
from typing import cast

from sqlalchemy import select
from sqlalchemy.orm import Session, aliased
from sqlalchemy.orm.attributes import set_attribute

from app.db.models import ManagedRoute, Node, ProxyHost, ProxyInbound
from app.models.managed_routes import Mode
from app.models.proxy import ManagedHostOption, ProxyHostALPN, ProxyHostSecurity


def profile_tag(route: ManagedRoute) -> str:
    return route.exit_inbound_tag if route.mode == "haproxy" else route.entry_inbound_tag


def publishable(route: ManagedRoute) -> bool:
    if not route.enabled or not route.listen_address or ip_address(route.listen_address).is_loopback:
        return False
    address = _address(route, route.entry_node).strip().lower().rstrip(".")
    try:
        ip = ip_address(address)
    except ValueError:
        return (
            bool(address)
            and address not in {"localhost", "localhost.localdomain"}
            and not address.endswith(".localhost")
        )
    return not (ip.is_unspecified or ip.is_loopback or ip.is_multicast or ip.is_link_local)


def host_available(host: ProxyHost) -> bool:
    return not host.is_disabled and (host.managed_route is None or publishable(host.managed_route))


def _address(route: ManagedRoute, entry: Node) -> str:
    return str(entry.address) if ip_address(route.listen_address).is_unspecified else route.listen_address


def list_host_options(db: Session) -> list[ManagedHostOption]:
    exit_node = aliased(Node)
    rows = db.execute(
        select(ManagedRoute, Node, exit_node)
        .join(Node, Node.id == ManagedRoute.entry_node_id)
        .join(exit_node, exit_node.id == ManagedRoute.exit_node_id)
        .where(ManagedRoute.enabled.is_(True), ManagedRoute.pending_operation_id.is_(None))
        .order_by(Node.name, ManagedRoute.entry_inbound_tag)
    )
    return [
        ManagedHostOption(
            id=route.id,
            entry_node_id=route.entry_node_id,
            entry_node_name=str(entry.name or entry.address),
            entry_inbound_tag=route.entry_inbound_tag,
            mode=cast(Mode, route.mode),
            public_address=_address(route, entry),
            public_port=route.listen_port,
            exit_node_id=route.exit_node_id,
            exit_node_name=str(exit.name or exit.address),
            exit_inbound_tag=route.exit_inbound_tag,
            profile_inbound_tag=profile_tag(route),
        )
        for route, entry, exit in rows
        if publishable(route)
    ]


def _project(host: ProxyHost, route: ManagedRoute, entry: Node) -> None:
    # These are legacy ORM Column descriptors. set_attribute preserves normal ORM
    # change tracking for both scalar overrides and node relationships.
    values = {
        "address": _address(route, entry),
        "port": route.listen_port,
        "nodes": [entry],
        "balancer_nodes_source": "host",
        "balancer_nodes": [],
        "security": ProxyHostSecurity.inbound_default,
        "sni": None,
        "path": None,
        "host": None,
        "alpn": ProxyHostALPN.none,
        "allowinsecure": False,
        "use_sni_as_host": False,
        "xhttp_extra": None,
    }
    for field, value in values.items():
        set_attribute(host, field, value)


def bind_route(db: Session, target: ProxyHost, payload, inbound_tag: str) -> None:
    old_id = target.managed_route_id
    route_id = payload.managed_route_id if "managed_route_id" in payload.model_fields_set else old_id
    if route_id is None:
        target.managed_route_id = None
        return
    if target.is_placeholder:
        raise ValueError("A placeholder cannot use a managed route")
    route = db.scalar(select(ManagedRoute).where(ManagedRoute.id == route_id).with_for_update())
    if route is None or (route_id != old_id and (not publishable(route) or route.pending_operation_id)):
        raise ValueError("Select an applied route with a public listener")
    if inbound_tag != profile_tag(route):
        raise ValueError(f"Managed route requires host profile inbound {profile_tag(route)}")
    target.managed_route_id = route.id
    _project(target, route, route.entry_node)


def sync_route_hosts(db: Session, route: ManagedRoute) -> bool:
    """Called under the route write lock when its confirmed configuration changes."""
    hosts = list(db.scalars(select(ProxyHost).where(ProxyHost.managed_route_id == route.id).with_for_update()))
    if hosts:
        tag = profile_tag(route)
        inbound = db.scalar(select(ProxyInbound).where(ProxyInbound.tag == tag))
        if inbound is None:
            inbound = ProxyInbound(tag=tag)
            db.add(inbound)
        for host in hosts:
            host.inbound = inbound
            _project(host, route, route.entry_node)
    return bool(hosts)
