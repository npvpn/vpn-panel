"""Resolve routes against the same effective inbound catalog as Xray."""

from ipaddress import IPv4Address

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app import xray
from app.db.models import CascadeRoute, ManagedRoute, Node
from app.models.managed_routes import EntryInbound, ExitInbound, ExitNode
from app.models.node import NodeRole, NodeStatus
from app.models.proxy import ProxyTypes
from app.services.route_node_changes import check_cascade_catalog
from app.xray.inbound_filter import filtered_inbounds
from app.xray.route_bindings import binding_conflicts


def ipv4(address):
    try:
        return str(IPv4Address(address))
    except ValueError:
        return None


def client_tcp(raw):
    stream = raw.get("streamSettings") or {}
    network = stream.get("network", "tcp")
    if raw.get("protocol") not in ProxyTypes._value2member_map_ or network not in {
        "tcp",
        "raw",
        "ws",
        "grpc",
        "http",
        "h2",
        "httpupgrade",
        "xhttp",
        "splithttp",
    }:
        return False
    if raw["protocol"] == "shadowsocks":
        protocols = (raw.get("settings") or {}).get("network", "tcp,udp").split(",")
        return "tcp" in [item.strip() for item in protocols]
    return True


def node_inbounds(node):
    allowed = {item.tag for item in node.inbounds}
    for raw in xray.config.get("inbounds", []):
        tag = raw["tag"]
        if tag not in xray.config.inbounds_by_tag or (allowed and tag not in allowed):
            continue
        listen = ipv4(raw.get("listen", "0.0.0.0"))
        port = raw.get("port")
        if (
            listen is not None
            and not IPv4Address(listen).is_loopback
            and not IPv4Address(listen).is_multicast
            and type(port) is int
            and 0 < port <= 65535
            and port not in (node.port, node.api_port)
            and client_tcp(raw)
        ):
            yield raw, listen, port


def catalog(db, entry):
    legacy = {row.entry_inbound_tag for row in entry.cascade_routes}
    legacy.update(db.scalars(select(CascadeRoute.cascade_inbound_tag).where(CascadeRoute.exit_node_id == entry.id)))
    legacy.update(
        db.scalars(
            select(ManagedRoute.exit_inbound_tag).where(
                ManagedRoute.exit_node_id == entry.id, ManagedRoute.enabled.is_(True)
            )
        )
    )
    inbounds = [
        EntryInbound(tag=raw["tag"], listen_address=listen, port=port, legacy_cascade=raw["tag"] in legacy)
        for raw, listen, port in node_inbounds(entry)
    ]
    reserved = set(
        db.execute(
            select(ManagedRoute.entry_node_id, ManagedRoute.entry_inbound_tag).where(
                ManagedRoute.xray_excluded.is_(True)
            )
        ).all()
    )
    exits = []
    for node in db.scalars(
        select(Node)
        .where(Node.id != entry.id, Node.status == NodeStatus.connected)
        .options(selectinload(Node.inbounds))
        .order_by(Node.id)
    ):
        if not ipv4(node.address) or IPv4Address(node.address).is_loopback or node.config_apply_pending:
            continue
        options = []
        for raw, listen, port in node_inbounds(node):
            if (node.id, raw["tag"]) in reserved or listen not in ("0.0.0.0", node.address):
                continue
            stream = raw.get("streamSettings") or {}
            reality = stream.get("realitySettings") or {}
            options.append(
                ExitInbound(
                    tag=raw["tag"],
                    port=port,
                    cascade=bool(
                        node.role == NodeRole.exit
                        and (node.cascade_params or {}).get("uuid")
                        and raw.get("protocol") == "vless"
                        and stream.get("network", "tcp") in ("tcp", "raw")
                        and stream.get("security") == "reality"
                        and reality.get("privateKey")
                        and reality.get("serverNames")
                    ),
                )
            )
        if options:
            exits.append(
                ExitNode(
                    id=node.id,
                    name=node.name or node.address,
                    address=node.address,
                    inbounds=options,
                    haproxy_compatible=bool(entry.is_bs) == bool(node.is_bs),
                )
            )
    return inbounds, exits


def _effective_inbounds(config, allowed):
    raw = config.get("inbounds", [])
    return filtered_inbounds(raw, config.inbounds_by_tag, allowed) if allowed else raw


def overlaps_catalog_listener(node, candidate):
    inbounds = _effective_inbounds(xray.config, [row.tag for row in node.inbounds])
    return bool(binding_conflicts(inbounds, [(candidate.tag, candidate.listen_address, candidate.port)]))


def validate_managed_bindings(db, config):
    """Reject catalog edits before publishing them in memory, on disk or to Xray."""
    check_cascade_catalog(db, config)
    routes = db.scalars(
        select(ManagedRoute)
        .where(
            (ManagedRoute.revision > 0)
            | ManagedRoute.pending_operation_id.is_not(None)
            | ManagedRoute.xray_excluded.is_(True)
            | ManagedRoute.xray_exit_node_id.is_not(None)
        )
        .options(selectinload(ManagedRoute.entry_node).selectinload(Node.inbounds))
    )
    by_node = {}
    for route in routes:
        by_node.setdefault(route.entry_node, []).append(
            (route.entry_inbound_tag, route.listen_address, route.listen_port)
        )
    for node, bindings in by_node.items():
        inbounds = _effective_inbounds(config, [row.tag for row in node.inbounds])
        conflicts = binding_conflicts(inbounds, bindings)
        if conflicts:
            raise ValueError(
                f"Конфликт слушателя управляемого маршрута на ноде {node.id}: {', '.join(sorted(conflicts))}"
            )
