import asyncio
import json
import time
from concurrent.futures import Future
from threading import Lock

import commentjson
from fastapi import APIRouter, Depends, HTTPException, WebSocket
from starlette.websockets import WebSocketDisconnect

from app import xray
from app.db import Session, crud, get_db
from app.db.models import CascadeRoute, ManagedRoute, Node
from app.models.admin import Admin
from app.models.core import CoreStats, MasterInbounds
from app.models.node import NodeRole
from app.services.route_catalog import validate_managed_bindings
from app.utils import responses
from app.xray import XRayConfig
from app.xray.config_changes import classify_config_change
from app.xray.node_config import node_has_local_connection, node_uses_inbound
from config import XRAY_JSON

router = APIRouter(tags=["Core"], prefix="/api", responses={401: responses._401})

_core_config_apply_lock = Lock()
_core_config_apply_completed = True
_node_config_restarts: dict[int, Future] = {}


def _infrastructure_tags(config) -> set[str]:
    """Теги, которые не фильтруются по назначенным ноде прокси-inbound'ам."""
    return {inbound["tag"] for inbound in config.get("inbounds", [])} - set(config.inbounds_by_tag)


def _cascade_dependent_node_ids(db: Session, inbound_tags: frozenset[str]) -> set[int]:
    """Entry-ноды, чей cascade-outbound читает один из изменённых тегов."""
    if not inbound_tags:
        return set()

    legacy_rows = db.query(CascadeRoute).filter(CascadeRoute.cascade_inbound_tag.in_(inbound_tags)).all()
    managed_rows = db.query(ManagedRoute).filter(ManagedRoute.xray_exit_node_id.is_not(None)).all()
    managed_bindings = {(row.entry_node_id, row.entry_inbound_tag) for row in managed_rows}
    managed_dependents = {row.entry_node_id for row in managed_rows if row.xray_exit_tag in inbound_tags}
    entry_ids = {row.entry_node_id for row in legacy_rows}
    roles = dict(db.query(Node.id, Node.role).filter(Node.id.in_(entry_ids)).all())
    legacy_dependents = {
        row.entry_node_id
        for row in legacy_rows
        if roles.get(row.entry_node_id) == NodeRole.entry
        and (row.entry_node_id, row.entry_inbound_tag) not in managed_bindings
    }
    return legacy_dependents | managed_dependents


@router.websocket("/core/logs")
async def core_logs(websocket: WebSocket, db: Session = Depends(get_db)):
    token = websocket.query_params.get("token") or websocket.headers.get("Authorization", "").removeprefix("Bearer ")
    admin = Admin.get_admin(token, db)
    if not admin:
        return await websocket.close(reason="Unauthorized", code=4401)

    if not admin.is_sudo:
        return await websocket.close(reason="You're not allowed", code=4403)

    interval = websocket.query_params.get("interval")
    if interval:
        try:
            interval = float(interval)
        except ValueError:
            return await websocket.close(reason="Invalid interval value", code=4400)
        if interval > 10:
            return await websocket.close(reason="Interval must be more than 0 and at most 10 seconds", code=4400)

    await websocket.accept()

    cache = ""
    last_sent_ts = 0
    with xray.core.get_logs() as logs:
        while True:
            if interval and time.time() - last_sent_ts >= interval and cache:
                try:
                    await websocket.send_text(cache)
                except (WebSocketDisconnect, RuntimeError):
                    break
                cache = ""
                last_sent_ts = time.time()

            if not logs:
                try:
                    await asyncio.wait_for(websocket.receive(), timeout=0.2)
                    continue
                except TimeoutError:
                    continue
                except (WebSocketDisconnect, RuntimeError):
                    break

            log = logs.popleft()

            if interval:
                cache += f"{log}\n"
                continue

            try:
                await websocket.send_text(log)
            except (WebSocketDisconnect, RuntimeError):
                break


@router.get("/core", response_model=CoreStats)
def get_core_stats(admin: Admin = Depends(Admin.get_current)):
    """Retrieve core statistics such as version and uptime."""
    return CoreStats(
        version=xray.core.version,
        started=xray.core.started,
        logs_websocket=router.url_path_for("core_logs"),
    )


@router.post("/core/restart", responses={403: responses._403})
def restart_core(admin: Admin = Depends(Admin.check_sudo_admin)):
    """Restart the core and all connected nodes."""
    startup_config = xray.core.restart()

    for node_id, node in list(xray.nodes.items()):
        if node.connected:
            xray.operations.restart_node(node_id, startup_config)

    return {}


@router.get("/core/config", responses={403: responses._403})
def get_core_config(admin: Admin = Depends(Admin.check_sudo_admin)) -> dict:
    """Get the current core configuration."""
    with open(XRAY_JSON) as f:
        config = commentjson.loads(f.read())

    return config


@router.put("/core/config", responses={403: responses._403})
def modify_core_config(
    payload: dict, admin: Admin = Depends(Admin.check_sudo_admin), db: Session = Depends(get_db)
) -> dict:
    """Modify the core configuration and restart the core."""
    try:
        config = XRayConfig(payload, api_port=xray.config.api_port)
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))

    try:
        validate_managed_bindings(db, config)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc

    global _core_config_apply_completed
    with _core_config_apply_lock:
        previous_config = xray.config
        change = classify_config_change(previous_config, config)
        retry_node_ids = set()
        for node_id, future in list(_node_config_restarts.items()):
            if future.done() and not future.cancelled() and future.exception() is None and future.result() is not False:
                del _node_config_restarts[node_id]
            else:
                retry_node_ids.add(node_id)
        if _core_config_apply_completed and not change.common_changed and not change.changed_inbound_tags:
            for node_id in retry_node_ids:
                if node_id in xray.nodes:
                    _node_config_restarts[node_id] = xray.operations.restart_node(node_id)
            return payload

        infrastructure_tags = (
            _infrastructure_tags(previous_config) | _infrastructure_tags(config)
        ) & change.changed_inbound_tags
        restart_all_nodes = not _core_config_apply_completed or change.common_changed or bool(infrastructure_tags)
        cascade_node_ids = set() if restart_all_nodes else _cascade_dependent_node_ids(db, change.changed_inbound_tags)
        _core_config_apply_completed = False
        # Очередь нод строит снимок при исполнении, поэтому публикуем кандидат до
        # постановки рестартов. Флаг выше не даёт сбою превратить повтор в no-op.
        xray.config = config
        with open(XRAY_JSON, "w") as f:
            f.write(json.dumps(payload, indent=4))

        startup_config = xray.core.restart()
        for node_id, node in list(xray.nodes.items()):
            needs_restart = (
                node_id in retry_node_ids
                or restart_all_nodes
                or node_id in cascade_node_ids
                or any(node_uses_inbound(node, inbound_tag) for inbound_tag in change.changed_inbound_tags)
            )
            if needs_restart and (node_id in retry_node_ids or node_has_local_connection(node)):
                restart = xray.operations.restart_node(node_id, startup_config)
                _node_config_restarts[node_id] = restart
                if restart.done():
                    restart.result()

        xray.hosts.update()
        _core_config_apply_completed = True

    return payload


@router.get("/master/inbounds", response_model=MasterInbounds, responses={403: responses._403})
def get_master_inbounds(
    db: Session = Depends(get_db),
    admin: Admin = Depends(Admin.check_sudo_admin),
) -> MasterInbounds:
    """Инбаунды, поднятые на главном сервере (Master). Пусто ⇒ все инбаунды."""
    return MasterInbounds(inbounds=crud.get_master_inbound_tags(db))


@router.put("/master/inbounds", response_model=MasterInbounds, responses={403: responses._403})
def modify_master_inbounds(
    payload: MasterInbounds,
    db: Session = Depends(get_db),
    admin: Admin = Depends(Admin.check_sudo_admin),
) -> MasterInbounds:
    """Задать инбаунды Master и перезапустить главный core (ноды не трогаем)."""
    # оставить только известные прокси-инбаунды (неизвестные молча отбрасываем)
    known = set(xray.config.inbounds_by_tag.keys())
    tags = [t for t in payload.inbounds if t in known]

    crud.set_master_inbounds(db, tags)
    xray.operations.refresh_master_inbounds(db)
    xray.core.restart()
    return MasterInbounds(inbounds=tags)
