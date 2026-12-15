from fastapi import APIRouter, Depends, HTTPException

from app import __version__, xray
from app.db import Session, crud, get_db
from app.models.admin import Admin
from app.models.host_injection import InjectionPreview, InjectionPreviewRequest
from app.models.proxy import ManagedHostOption, ProxyHost, ProxyInbound, ProxyTypes
from app.models.system import SystemStats
from app.models.user import UserStatus
from app.services import xray_templates as xray_templates_service
from app.services.address_history import LocationComposition, location_members
from app.services.managed_host_routes import list_host_options
from app.utils import responses
from app.utils.system import cpu_usage, memory_usage, realtime_bandwidth

router = APIRouter(tags=["System"], prefix="/api", responses={401: responses._401})


@router.post("/hosts/injection/preview", response_model=InjectionPreview)
def preview_host_injection(
    payload: InjectionPreviewRequest,
    db: Session = Depends(get_db),
    admin: Admin = Depends(Admin.check_sudo_admin),
):
    del admin
    return xray_templates_service.preview_injection(db, payload, set(xray.config.inbounds_by_tag))


@router.get("/hosts/{host_id}/composition", response_model=LocationComposition)
def inspect_host_composition(
    host_id: int,
    bot_username: str | None = None,
    db: Session = Depends(get_db),
    admin: Admin = Depends(Admin.check_sudo_admin),
):
    if bot_username is not None and crud.get_bot(db, bot_username) is None:
        raise HTTPException(status_code=404, detail="Unknown bot")
    locations = location_members(db, bot_username, set(xray.config.inbounds_by_tag), set(), inspect_host_id=host_id)
    if not locations:
        raise HTTPException(status_code=404, detail="Location unavailable")
    return locations[0]


@router.get("/system", response_model=SystemStats)
def get_system_stats(db: Session = Depends(get_db), admin: Admin = Depends(Admin.get_current)):
    """Fetch system stats including memory, CPU, and user metrics."""
    mem = memory_usage()
    cpu = cpu_usage()
    system = crud.get_system_usage(db)
    dbadmin: Admin | None = crud.get_admin(db, admin.username)

    total_user = crud.get_users_count(db, admin=dbadmin if not admin.is_sudo else None)
    users_active = crud.get_users_count(db, status=UserStatus.active, admin=dbadmin if not admin.is_sudo else None)
    users_disabled = crud.get_users_count(db, status=UserStatus.disabled, admin=dbadmin if not admin.is_sudo else None)
    users_on_hold = crud.get_users_count(db, status=UserStatus.on_hold, admin=dbadmin if not admin.is_sudo else None)
    users_expired = crud.get_users_count(db, status=UserStatus.expired, admin=dbadmin if not admin.is_sudo else None)
    users_limited = crud.get_users_count(db, status=UserStatus.limited, admin=dbadmin if not admin.is_sudo else None)
    online_users = crud.count_online_users(db, 24)
    realtime_bandwidth_stats = realtime_bandwidth()

    return SystemStats(
        version=__version__,
        mem_total=mem.total,
        mem_used=mem.used,
        cpu_cores=cpu.cores,
        cpu_usage=cpu.percent,
        total_user=total_user,
        online_users=online_users,
        users_active=users_active,
        users_disabled=users_disabled,
        users_expired=users_expired,
        users_limited=users_limited,
        users_on_hold=users_on_hold,
        incoming_bandwidth=system.uplink,
        outgoing_bandwidth=system.downlink,
        incoming_bandwidth_speed=realtime_bandwidth_stats.incoming_bytes,
        outgoing_bandwidth_speed=realtime_bandwidth_stats.outgoing_bytes,
    )


@router.get("/inbounds", response_model=dict[ProxyTypes, list[ProxyInbound]])
def get_inbounds(admin: Admin = Depends(Admin.get_current)):
    """Retrieve inbound configurations grouped by protocol."""
    return xray.config.inbounds_by_protocol


def _host_response(db, *, exclude_placeholders: bool = False, exclude_hidden: bool = False):
    from app.xray.host_injection import template_injection

    lookup = xray_templates_service.build_template_lookup(xray_templates_service.get_active_bodies(db))
    result: dict[str, list[ProxyHost]] = {}
    for tag in xray.config.inbounds_by_tag:
        result[tag] = []
        for host in crud.get_hosts(db, tag):
            if (exclude_placeholders and host.is_placeholder) or (exclude_hidden and host.is_hidden):
                continue
            view = ProxyHost.model_validate(host)
            try:
                view.template_injection = template_injection(lookup(host.client_config_id))
            except ValueError:
                # Template editor reports the precise validation error; preserve host editability.
                view.template_injection = None
            result[tag].append(view)
    return result


@router.get("/managed-routes/host-options", response_model=list[ManagedHostOption])
def managed_route_host_options(db: Session = Depends(get_db), admin: Admin = Depends(Admin.check_sudo_admin)):
    return list_host_options(db)


@router.get("/hosts", response_model=dict[str, list[ProxyHost]], responses={403: responses._403})
def get_hosts(
    exclude_placeholders: bool = False,
    exclude_hidden: bool = False,
    db: Session = Depends(get_db),
    admin: Admin = Depends(Admin.check_sudo_admin),
):
    """Get a list of proxy hosts grouped by inbound tag."""
    return _host_response(db, exclude_placeholders=exclude_placeholders, exclude_hidden=exclude_hidden)


@router.put("/hosts", response_model=dict[str, list[ProxyHost]], responses={403: responses._403})
def modify_hosts(
    modified_hosts: dict[str, list[ProxyHost]],
    db: Session = Depends(get_db),
    admin: Admin = Depends(Admin.check_sudo_admin),
):
    """Modify proxy hosts and update the configuration."""
    for inbound_tag in modified_hosts:
        if inbound_tag not in xray.config.inbounds_by_tag:
            raise HTTPException(status_code=400, detail=f"Inbound {inbound_tag} doesn't exist")

    try:
        for hosts in modified_hosts.values():
            for host in hosts:
                if host.is_placeholder:
                    continue
                xray_templates_service.assert_host_config_assignment(db, host.id, host.client_config_id)
    except xray_templates_service.XrayTemplateError as exc:
        raise HTTPException(status_code=422, detail={"client_config_id": str(exc)}) from exc

    try:
        crud.update_hosts_batch(db, modified_hosts)
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))

    xray.hosts.update()

    return _host_response(db)
