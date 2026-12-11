"""Protect registered routes during ordinary node CRUD and legacy cascade edits."""

from sqlalchemy import delete, or_, select, update

from app import xray
from app.db.models import CascadeRoute, ManagedRoute, ManagedRouteOperation, Node, ProxyHost
from app.models.node import NodeRole
from app.xray.cascade_config import XHTTP_NETWORKS


class RouteNodeConflict(ValueError):
    pass


def _xhttp_tcp_finalmask_tags(config):
    tags = set()
    for inbound in config.get("inbounds") or []:
        stream = inbound.get("streamSettings") or {}
        mask = stream.get("finalmask", stream.get("finalMask")) or {}
        if stream.get("network") in XHTTP_NETWORKS and isinstance(mask, dict) and mask.get("tcp"):
            tags.add(inbound["tag"])
    return tags


def _reject_masked_cascade_tags(tags):
    if tags:
        raise RouteNodeConflict(f"TCP FinalMask несовместим с XHTTP-каскадом на инбаундах {', '.join(sorted(tags))}")


def check_cascade_transports(routes):
    config = getattr(xray, "config", None)
    if routes and isinstance(config, dict):
        exit_tags = {route.cascade_inbound_tag for route in routes}
        _reject_masked_cascade_tags(exit_tags & _xhttp_tcp_finalmask_tags(config))


def check_cascade_catalog(db, config):
    masked_tags = _xhttp_tcp_finalmask_tags(config)
    if masked_tags:
        _reject_masked_cascade_tags(
            set(
                db.scalars(
                    select(CascadeRoute.cascade_inbound_tag)
                    .join(Node, CascadeRoute.entry_node_id == Node.id)
                    .where(Node.role == NodeRole.entry, CascadeRoute.cascade_inbound_tag.in_(masked_tags))
                )
            )
        )


def _dependencies(db, node_id):
    return db.scalars(
        select(ManagedRoute)
        .where(
            or_(
                ManagedRoute.entry_node_id == node_id,
                ManagedRoute.exit_node_id == node_id,
                ManagedRoute.xray_exit_node_id == node_id,
            )
        )
        .with_for_update(read=True)
    ).all()


def _pending_destination(db, node_id):
    # A pending retarget can refer to an exit different from the confirmed one.
    return (
        db.scalar(
            select(ManagedRouteOperation.id)
            .join(ManagedRoute, ManagedRoute.pending_operation_id == ManagedRouteOperation.id)
            .where(ManagedRouteOperation.destination["exit_node_id"].as_integer() == node_id)
            .limit(1)
            .with_for_update(read=True)
        )
        is not None
    )


def check_node_edit(db, node, change):
    if _pending_destination(db, node.id):
        raise RouteNodeConflict("Выходная нода участвует в незавершённой операции")
    for route in _dependencies(db, node.id):
        if route.pending_operation_id:
            raise RouteNodeConflict("Завершите операцию маршрута перед редактированием ноды")
        if not route.enabled:
            continue
        endpoint_changed = any(
            getattr(change, name) is not None and getattr(change, name) != getattr(node, name)
            for name in ("address", "port", "api_port", "protocol", "role")
        )
        tag = route.entry_inbound_tag if route.entry_node_id == node.id else route.exit_inbound_tag
        legacy_collision = route.entry_node_id == node.id and any(
            r.entry_inbound_tag == tag for r in change.cascade_routes or []
        )
        bs_changed = route.mode == "haproxy" and change.is_bs is not None and change.is_bs != node.is_bs
        if (
            bs_changed
            or endpoint_changed
            or change.status == "disabled"
            or (change.inbounds and tag not in change.inbounds)
            or legacy_collision
        ):
            raise RouteNodeConflict(f"Сначала отключите управляемый маршрут {route.id}")


def get_removable_routes(db, node_id):
    if _pending_destination(db, node_id):
        raise RouteNodeConflict("Выходная нода участвует в незавершённой операции")
    routes = _dependencies(db, node_id)
    for route in routes:
        if (
            route.enabled
            or route.pending_operation_id
            or db.scalar(
                select(ProxyHost.id).where(ProxyHost.managed_route_id == route.id).limit(1).with_for_update(read=True)
            )
        ):
            raise RouteNodeConflict(f"Перед удалением ноды отключите маршрут {route.id} и отвяжите его хосты")
        if route.entry_node_id != node_id and route.revision and route.xray_excluded:
            raise RouteNodeConflict(f"Выберите другой выход для маршрута {route.id} перед удалением прежней ноды")
    return routes


def release_disabled_routes(db, node_id):
    for route in get_removable_routes(db, node_id):
        # Preserve the addressed UUID journal even on SQLite with foreign_keys off.
        db.execute(
            update(ManagedRouteOperation).where(ManagedRouteOperation.route_id == route.id).values(route_id=None)
        )
        db.execute(delete(ManagedRoute).where(ManagedRoute.id == route.id))
