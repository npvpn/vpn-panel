from collections.abc import Sequence
from random import randint
from typing import TYPE_CHECKING

from app import logger
from app.models.proxy import ProxyHostSecurity
from app.utils.store import DictStorage
from app.utils.system import check_port
from app.xray import operations
from app.xray.config import XRayConfig
from app.xray.core import XRayCore
from app.xray.host_addresses import (
    addresses_from_nodes,
    entry_nodes_by_address,
    host_has_bs_node,
    resolve_host_addresses,
    resolve_host_node_ids,
)
from app.xray.inbound_filter import apply_inbound_filter
from app.xray.node import XRayNode
from config import XRAY_ASSETS_PATH, XRAY_EXECUTABLE_PATH, XRAY_JSON
from xray_api import XRay as XRayAPI
from xray_api import exceptions, types
from xray_api import exceptions as exc

core = XRayCore(XRAY_EXECUTABLE_PATH, XRAY_ASSETS_PATH)

# Search for a free API port
try:
    for api_port in range(randint(10000, 60000), 65536):
        if not check_port(api_port):
            break
finally:
    config = XRayConfig(XRAY_JSON, api_port=api_port)
    del api_port
core.config_factory = lambda: config.include_db_users()

api = XRayAPI(config.api_host, config.api_port)

nodes: dict[int, XRayNode] = {}

# Кеш тегов инбаундов Master (пусто ⇒ Master поднимает все инбаунды).
# Обновляется через operations.refresh_master_inbounds(db).
master_inbound_tags: list[str] = []

# Число ботов на момент последней сборки кэша хостов. /sub читает его из памяти,
# без отдельного запроса. None — кэш ещё не собирали, предикат строгий.
panel_bot_count: int | None = None

# list(...) — снимок на момент вызова: refresh_master_inbounds мутирует список
# in-place (master_inbound_tags[:] = ...), а хук может читаться из потока
# APScheduler (core_health_check) параллельно с PUT-обновлением.
core.inbound_filter = lambda cfg: apply_inbound_filter(cfg, list(master_inbound_tags))


if TYPE_CHECKING:
    from app.db.models import ProxyHost


@DictStorage
def hosts(storage: dict):
    global panel_bot_count
    from app.db import GetDB, crud
    from app.services.managed_host_routes import host_available

    storage.clear()
    with GetDB() as db:
        panel_bot_count = crud.count_host_access_bots(db)
        for inbound_tag in config.inbounds_by_tag:
            inbound_hosts: Sequence[ProxyHost] = crud.get_hosts(db, inbound_tag)

            for host in inbound_hosts:
                if (
                    not host.is_disabled
                    and host.balancer_nodes_source == "selected"
                    and not resolve_host_addresses(host)
                ):
                    logger.warning("Host %s has no active own entry addresses", host.id)

            storage[inbound_tag] = [
                {
                    # NPVPN-2072: id хоста — сопоставить с UserNodePin.host_id при
                    # закреплении нод в AddressContext.pick.
                    "id": host.id,
                    "remark": host.remark,
                    "is_placeholder": bool(host.is_placeholder),
                    "address": resolve_host_addresses(host),
                    # Привязанные ноды хоста: по ним определяется БС-признак и БС-блокировки
                    # (NPVPN-1652), адрес хоста для этого не годится — он может быть доменом.
                    # Инвариант: адреса и node_ids строятся по одному множеству нод —
                    # обе функции живут рядом в host_addresses.py.
                    "node_ids": resolve_host_node_ids(host),
                    "entry_node_ids": {a: n.id for a, n in entry_nodes_by_address(host).items()},
                    # БС-хост для суффикса расхода в имени: хотя бы одна видимая нода с is_bs.
                    # Считается здесь, чтобы /sub не ходил в БД за признаком.
                    "is_bs": host_has_bs_node(host),
                    # Профиль клиентского routing этого хоста (NPVPN-2024). Лежит прямо
                    # в кэше, поэтому share.py не делает ни одного запроса к БД за
                    # привязками на каждую подписку.
                    "client_config_id": host.client_config_id,
                    # NPVPN-2072: признак для AddressContext.pick — заданы ли адреса
                    # нодами (тогда node_ids реально соответствуют address по индексу и
                    # взвешивание корректно) или статической строкой host.address
                    # (тогда node_ids — просто все привязанные ноды без порядкового
                    # соответствия, и взвешивать по ним нельзя).
                    "addresses_from_nodes": addresses_from_nodes(host),
                    "host_injection": host.host_injection,
                    "group_tag": host.group_tag,
                    "is_hidden": host.is_hidden,
                    "balancing": host.balancing,
                    "balancer_nodes_source": host.balancer_nodes_source,
                    # NPVPN-2072: настройки сужения лежат в кэше рядом с node_ids —
                    # рендер подписки не делает за ними ни одного запроса в БД.
                    "address_subset_enabled": bool(host.address_subset_enabled),
                    "address_subset_size": host.address_subset_size,
                    "address_rotation_days": host.address_rotation_days,
                    "port": host.port,
                    "path": host.path if host.path else None,
                    "sni": [i.strip() for i in host.sni.split(",")] if host.sni else [],
                    "host": [i.strip() for i in host.host.split(",")] if host.host else [],
                    "alpn": host.alpn.value,
                    "fingerprint": host.fingerprint.value,
                    # None means the tls is not specified by host itself and
                    #  complies with its inbound's settings.
                    "tls": None if host.security == ProxyHostSecurity.inbound_default else host.security.value,
                    "allowinsecure": host.allowinsecure,
                    "mux_enable": host.mux_enable,
                    "fragment_setting": host.fragment_setting,
                    "noise_setting": host.noise_setting,
                    "finalmask": host.finalmask,
                    "random_user_agent": host.random_user_agent,
                    "use_sni_as_host": host.use_sni_as_host,
                    "bot_usernames": host.bot_usernames,
                    "legacy_panel_access": bool(host.legacy_panel_access),
                    "xhttp_extra": host.xhttp_extra,
                    "order": host.order,
                }
                for host in inbound_hosts
                if host_available(host)
            ]

    from app.services.location_history import topology_changed

    topology_changed()


__all__ = [
    "config",
    "hosts",
    "core",
    "api",
    "nodes",
    "master_inbound_tags",
    "operations",
    "exceptions",
    "exc",
    "types",
    "XRayConfig",
    "XRayCore",
    "XRayNode",
]
