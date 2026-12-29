"""Подготовка доступных пользователю подключений; общий путь обычной выдачи и инжекта."""

from __future__ import annotations

import hashlib
import logging
import random
import secrets
from dataclasses import dataclass, replace

from app.subscription.address_context import AddressContext, settings_from_host
from app.subscription.bs_context import ZERO_STUB, BsContext
from app.subscription.torrent_context import TorrentContext
from app.xray.host_addresses import host_allowed_for_bot
from app.xray.host_injection import resolve_host_injection

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Endpoint:
    host_id: int | None
    address: str
    inbound: dict
    settings: dict
    node_id: int | None = None
    denied: bool = False


def prepare_candidates(
    inbounds: dict,
    proxies,
    format_variables,
    *,
    inbounds_by_tag,
    hosts_by_tag,
    is_json,
    template_for,
    bs=None,
    stub=None,
    subset=None,
    per_tunnel: bool = False,
    panel_bot_count: int | None = None,
    torrent=None,
) -> list[dict]:
    choose = min if per_tunnel else random.choice

    def expand_wildcard(value: str) -> str:
        if "*" not in value:
            return value
        salt = hashlib.sha256(value.encode()).hexdigest()[:16] if per_tunnel else secrets.token_hex(8)
        return value.replace("*", salt)

    bs = bs or BsContext.empty()
    torrent = torrent or TorrentContext.empty()
    stub = stub or ZERO_STUB
    subset = subset or AddressContext.disabled()
    _inbounds = []
    for protocol, tags in inbounds.items():
        for tag in tags:
            _inbounds.append((protocol, [tag]))
    index_dict = {proxy: index for index, proxy in enumerate(inbounds_by_tag.keys())}
    ordered_inbounds = sorted(_inbounds, key=lambda x: index_dict.get(x[1][0], float("inf")))
    user_bot_username = format_variables.get("BOT_USERNAME")

    candidates: list[dict] = []

    for protocol, tags in ordered_inbounds:
        settings = proxies.get(protocol)
        if not settings:
            continue

        format_variables.update({"PROTOCOL": protocol.name})
        for tag in tags:
            inbound = inbounds_by_tag.get(tag)
            if not inbound:
                continue

            format_variables.update({"TRANSPORT": inbound["network"]})
            for host in hosts_by_tag.get(tag, []):
                allowed_bot_usernames = host.get("bot_usernames") or []
                if not host_allowed_for_bot(
                    allowed_bot_usernames,
                    user_bot_username,
                    panel_bot_count=panel_bot_count,
                    legacy_user=bool(format_variables.get("LEGACY_PANEL_ACCESS")),
                    legacy_host=bool(host.get("legacy_panel_access")),
                ):
                    continue

                if host.get("is_disabled"):
                    continue
                if host.get("is_placeholder"):
                    candidates.append(
                        {
                            "order": host.get("order", 0),
                            "host": host,
                            "is_placeholder": True,
                            "remark": host["remark"].format_map(format_variables),
                        }
                    )
                    continue
                try:
                    injection = resolve_host_injection(host.get("host_injection"), template_for(host))
                except ValueError:
                    logger.warning("Host %s: invalid_injection", host.get("id"))
                    continue
                host_inbound = inbound.copy()

                sni = ""
                sni_list = host["sni"] or inbound["sni"]
                if sni_list:
                    sni = expand_wildcard(choose(sni_list))

                if sids := inbound.get("sids"):
                    host_inbound["sid"] = choose(sids)

                req_host = ""
                req_host_list = host["host"] or inbound["host"]
                if req_host_list:
                    req_host = expand_wildcard(choose(req_host_list))

                address = ""
                address_list = host["address"]
                if not injection and host.get("balancer_nodes_source") == "selected" and not address_list:
                    continue
                # Сужение — ДО расчёта balanced, который зависит от длины списка.
                # Отдельного исключения для БС-хостов не требуется: заблокированный
                # БС-хост уходит в ветку bs.is_blocked() ниже, где адрес подменяется
                # на заглушку и суженный список не используется вовсе; а у
                # незаблокированного БС-хоста сужение лишь концентрирует расход на
                # меньшем числе нод — БС-лимит считается агрегатом по юзеру
                # (aggregate_bs_usage), а не по ноде, поэтому учёт не ломается.
                if address_list and not injection:
                    address_list = subset.pick(
                        address_list,
                        host.get("node_ids") or [],
                        addresses_from_nodes=bool(host.get("addresses_from_nodes")),
                        host_id=host.get("id"),
                        # NPVPN-2072: размер подмножества и период ротации — свойства ХОСТА:
                        # у локаций разное число нод, и один размер на всего бота этого не
                        # выражал.
                        settings=settings_from_host(host),
                    )
                balanced = is_json and address_list and (len(address_list) > 1 or host.get("balancing") is not None)
                if address_list and not balanced:
                    address = expand_wildcard(choose(address_list))

                if host["path"] is not None:
                    path = host["path"].format_map(format_variables)
                else:
                    path = inbound.get("path", "").format_map(format_variables)

                if host.get("use_sni_as_host", False) and sni:
                    req_host = sni

                host_inbound.update(
                    {
                        "port": host["port"] or inbound["port"],
                        "sni": sni,
                        "host": req_host,
                        "tls": inbound["tls"] if host["tls"] is None else host["tls"],
                        "alpn": host["alpn"] if host["alpn"] else None,
                        "path": path,
                        "fp": host["fingerprint"] or inbound.get("fp", ""),
                        "ais": host["allowinsecure"] or inbound.get("allowinsecure", ""),
                        "mux_enable": host["mux_enable"],
                        "fragment_setting": host["fragment_setting"],
                        "noise_setting": host["noise_setting"],
                        "finalmask": host.get("finalmask"),
                        "random_user_agent": host["random_user_agent"],
                        "xhttp_extra": host["xhttp_extra"] or inbound.get("xhttp_extra"),
                    }
                )

                # Пер-серверный конфиг только для v2ray-json: привязка лежит на самом
                # хосте. Другие форматы про документы конфига не знают.
                add_kwargs = {}
                if is_json:
                    config_id = host.get("client_config_id")
                    if config_id is not None:
                        add_kwargs["client_config_id"] = config_id

                torrent_personal = host.get("id") in torrent.host_ids
                torrent_node_blocked = torrent.affects_node(host)
                candidate = {
                    "order": host.get("order", 0),
                    "blocked": bs.is_blocked(host),
                    "torrent_blocked": torrent_personal or torrent_node_blocked,
                    "torrent_personal": torrent_personal,
                    "torrent_node_blocked": torrent_node_blocked,
                    "host": host,
                    "injection": injection,
                    "host_inbound": host_inbound,
                    "settings": settings.model_dump(),
                    "add_kwargs": add_kwargs,
                    "remark": host["remark"].format_map(format_variables),
                    "balanced": balanced and is_json,
                    "balancing": host.get("balancing"),
                }
                if candidate["balanced"]:
                    candidate["addresses"] = [
                        expand_wildcard(addr).format_map(format_variables) for addr in address_list
                    ]
                else:
                    candidate["address"] = address.format_map(format_variables)
                resolved = candidate.get("addresses", [candidate.get("address", "")])
                if injection:
                    resolved = [expand_wildcard(addr).format_map(format_variables) for addr in address_list]
                entry_ids = host.get("entry_node_ids", {})
                candidate["endpoints"] = [
                    Endpoint(host.get("id"), addr, host_inbound, candidate["settings"], entry_ids.get(addr))
                    for addr in resolved
                    if addr
                ]
                if getattr(subset, "tunnel_pins", None):
                    candidate["full_endpoints"] = [
                        Endpoint(host.get("id"), addr, host_inbound, candidate["settings"], node_id)
                        for addr, node_id in entry_ids.items()
                    ]
                candidates.append(candidate)

    return candidates


def compose_endpoints(
    recipient,
    candidates,
    *,
    targets=None,
    selected_ids: set[int] | None = None,
    parents: dict[int, set[int]] | None = None,
):
    """Раскрываем сборки только в каталоге доступных пользователю подключений."""
    from time import monotonic

    from app.models.host_injection import MAX_ENDPOINTS, SELECTION_SECONDS
    from app.xray.host_injection import InjectionCatalog, InjectionError

    injection = recipient["injection"]
    deadline = monotonic() + SELECTION_SECONDS
    by_id = {item["host"].get("id"): item for item in candidates}
    selected = []
    counts: dict[str, int] = {}
    used = set()
    has_bs = False
    blocked = False
    unavailable = False
    torrent_blocked = False
    personal_excluded = False

    denied_ids = {i for i, item in by_id.items() if item.get("torrent_personal")}

    def injection_for(host):
        nonlocal torrent_blocked
        item = by_id[host["id"]]
        if selected_ids is not None:
            selected_ids.add(host["id"])
        # A blocked node closes the whole profile, even for an empty or repeated subtree.
        if item.get("torrent_node_blocked"):
            torrent_blocked = True
        return item["injection"]

    def add_source(item, prefix=None, name=None, personal=False):
        nonlocal blocked, has_bs, unavailable, torrent_blocked, personal_excluded
        if item.get("torrent_node_blocked"):
            torrent_blocked = True
            return
        personal = personal or item.get("torrent_personal", False)
        personal_excluded = personal_excluded or personal
        if item["blocked"]:
            blocked = True
            return
        endpoints = item["endpoints"]
        if targets:
            endpoints = [e for e in item.get("full_endpoints", endpoints) if (e.host_id, e.node_id) in targets]
        if not endpoints:
            unavailable = True
            return
        has_bs = has_bs or item["host"].get("is_bs", False)
        for index, endpoint in enumerate(endpoints):
            if prefix is not None:
                count = counts.get(prefix, 0) + 1
                counts[prefix] = count
                tag = prefix if count == 1 else f"{prefix}-{count}"
            else:
                tag = name if index == 0 else f"{name}-{index + 1}"
            if not tag or not tag.strip() or tag in used:
                raise InjectionError("outbound_tag_collision")
            used.add(tag)
            if personal:
                endpoint = replace(endpoint, denied=True)
            selected.append((tag, endpoint))
            if len(selected) > MAX_ENDPOINTS:
                raise InjectionError("too_many_endpoints")

    if injection.addVirtualHostAsOutbound:
        add_source(recipient, prefix="proxy")
    catalog = InjectionCatalog(
        [item["host"] for item in candidates],
        injection_for=injection_for,
        deadline=deadline,
        denied_ids=denied_ids,
        parents=parents,
    )
    prefixes = set()
    for group in injection.injectHosts:
        if group.tagPrefix in prefixes:
            raise InjectionError("duplicate_group_prefix")
        if group.tagPrefix is not None:
            prefixes.add(group.tagPrefix)
        sources = catalog.expand(
            group,
            recipient["host"],
            report=lambda code, source: logger.warning(
                "Host %s: %s source=%s", recipient["host"].get("id"), code, source
            ),
        )
        for host, denied in sources:
            name = host.get("group_tag") if group.useHostTagAsTag else None
            add_source(by_id[host["id"]], prefix=group.tagPrefix, name=name or host.get("remark"), personal=denied)
        if not sources:
            logger.warning("Host %s: empty_injection_group", recipient["host"].get("id"))
    if torrent_blocked or (personal_excluded and all(ep.denied for _, ep in selected)):
        return [], False, False, True
    return selected, has_bs, blocked and not unavailable, False
