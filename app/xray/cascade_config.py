"""Чистая генерация каскадной части конфига под роль ноды (NPVPN-1472 v2).

Связка вход→выход строится поверх обычного VLESS+REALITY инбаунда из каталога
xray_config.json (а не служебного сгенерённого инбаунда). На выходной — в выбранный
инбаунд дописывается служебный cascade-client; на входной — outbound на этот инбаунд
с параметрами, прочитанными из его определения (резолвинг — в operations.py).

Без тяжёлых импортов (app.db, config, xray_api), чтобы покрываться pytest без БД.
cascade_config копирует входной конфиг (base_config.copy() → deepcopy у XRayConfig)
и не мутирует оригинал.
"""

from __future__ import annotations

from copy import deepcopy
from hashlib import sha256

from app.xray.route_bindings import binding_conflicts

CASCADE_CLIENT_FLOW = "xtls-rprx-vision"
CASCADE_FINGERPRINT = "chrome"
CASCADE_OUTBOUND_PREFIX = "CASCADE_OUT_"
XHTTP_NETWORKS = ("xhttp", "splithttp")
_XHTTP_NON_CLIENT_SETTINGS = {
    "headers",  # On an inbound these are response headers.
    "downloadSettings",  # Keep both directions on the configured exit.
    "noSSEHeader",
    "scMaxBufferedPosts",
    "scStreamUpServerSecs",
    "serverMaxHeaderBytes",
}


def cascade_xhttp_settings(stream: dict) -> dict | None:
    if stream.get("network") not in XHTTP_NETWORKS:
        return None

    # Xray gives xhttpSettings precedence over the splithttpSettings alias.
    settings = stream.get("xhttpSettings")
    if settings is None:
        settings = stream.get("splithttpSettings") or {}
    client_settings = deepcopy({key: value for key, value in settings.items() if key not in _XHTTP_NON_CLIENT_SETTINGS})
    extra = client_settings.get("extra")
    if isinstance(extra, dict):
        for key in _XHTTP_NON_CLIENT_SETTINGS:
            extra.pop(key, None)
    return client_settings


def cascade_outbound_tag(exit_node_id: int, cascade_inbound_tag: str, exit_address: str | None = None) -> str:
    if exit_address:
        # Xray selectors match by prefix. Keep address variants out of the
        # legacy tag's prefix and give all variants tags of the same length.
        key = f"{exit_node_id}/{exit_address}/{cascade_inbound_tag}"
        return f"{CASCADE_OUTBOUND_PREFIX}addr_{sha256(key.encode()).hexdigest()}"
    return f"{CASCADE_OUTBOUND_PREFIX}{exit_node_id}_{cascade_inbound_tag}"


def _route_outbound_tag(route: dict) -> str:
    return cascade_outbound_tag(route["exit_node_id"], route["cascade_inbound_tag"], route.get("exit_address"))


def _inject_cascade_client(inbound: dict, uuid: str) -> dict:
    """Копия инбаунда с дописанным служебным cascade-клиентом (идемпотентно)."""
    new_inbound = dict(inbound)
    settings = dict(new_inbound.get("settings") or {})
    clients = list(settings.get("clients") or [])
    if not any(c.get("id") == uuid for c in clients):
        client = {"id": uuid}
        if (inbound.get("streamSettings") or {}).get("network") not in XHTTP_NETWORKS:
            client["flow"] = CASCADE_CLIENT_FLOW
        clients.append(client)
    settings["clients"] = clients
    new_inbound["settings"] = settings
    return new_inbound


def build_cascade_outbound(route: dict) -> dict:
    """VLESS+REALITY outbound с входной ноды на каталожный инбаунд выходной.

    Параметры REALITY (publicKey/shortId/serverName/fingerprint) и port уже разрешены в
    operations.py из определения cascade-инбаунда; fingerprint фоллбэчится на CASCADE_FINGERPRINT.
    """
    # NPVPN-2657: выход с VLESS Encryption пускает только с ключом; без шифрования — none.
    user = {"id": route["uuid"], "encryption": route.get("encryption") or "none"}
    stream = {
        "network": "tcp",
        "security": "reality",
        "realitySettings": {
            "show": False,
            "fingerprint": route.get("fingerprint") or CASCADE_FINGERPRINT,
            "serverName": route["sni"],
            "publicKey": route["public_key"],
            "shortId": route["short_id"],
        },
    }
    if route.get("xhttp_settings") is not None:
        stream.update(network="xhttp", xhttpSettings=route["xhttp_settings"])
    else:
        user["flow"] = CASCADE_CLIENT_FLOW

    return {
        "tag": _route_outbound_tag(route),
        "protocol": "vless",
        "settings": {
            "vnext": [
                {
                    "address": route["address"],
                    "port": route["port"],
                    "users": [user],
                }
            ],
        },
        "streamSettings": stream,
    }


def build_routing_rule(route: dict) -> dict:
    """Завернуть трафик с entry_inbound_tag в cascade-outbound нужной выходной."""
    return {
        "type": "field",
        "inboundTag": [route["entry_inbound_tag"]],
        "outboundTag": _route_outbound_tag(route),
    }


BALANCER_STRATEGIES = ("random", "roundRobin", "leastPing", "leastLoad")
OBSERVATORY_PROBE_URL = "https://www.google.com/generate_204"
OBSERVATORY_INTERVAL = "10s"


def cascade_balancer_tag(entry_inbound_tag: str) -> str:
    return f"CASCADE_BAL_{entry_inbound_tag}"


def build_balancer(balancer_tag: str, selector: list, strategy: str) -> dict:
    """Балансировщик xray по группе cascade-outbound'ов одного входного инбаунда."""
    strategy_type = strategy if strategy in BALANCER_STRATEGIES else "random"
    return {
        "tag": balancer_tag,
        "selector": selector,
        "strategy": {"type": strategy_type},
    }


def build_balancer_rule(entry_inbound_tag: str, balancer_tag: str) -> dict:
    return {
        "type": "field",
        "inboundTag": [entry_inbound_tag],
        "balancerTag": balancer_tag,
    }


def build_observatory() -> dict:
    return {
        "subjectSelector": [CASCADE_OUTBOUND_PREFIX],
        "probeUrl": OBSERVATORY_PROBE_URL,
        "probeInterval": OBSERVATORY_INTERVAL,
    }


def build_burst_observatory() -> dict:
    return {
        "subjectSelector": [CASCADE_OUTBOUND_PREFIX],
        "pingConfig": {
            "destination": OBSERVATORY_PROBE_URL,
            "interval": OBSERVATORY_INTERVAL,
            "connectivity": "",
            "timeout": "3s",
            "sampling": 3,
        },
    }


def cascade_config(
    base_config,
    *,
    role,
    cascade_clients=None,
    entry_routes=None,
    strategy="random",
    excluded_tags=(),
    managed_entry_tags=(),
    managed_bindings=(),
):
    """Добавить каскадную часть конфига по роли ноды.

    role="exit"  → в указанные каталожные инбаунды дописать служебный cascade-client.
    role="entry" → добавить outbound для каждой пары exit/inbound и адреса + routing.
    role="direct"/нет данных → вернуть base_config без изменений.
    Базовые inbounds/outbounds/routing сохраняются — каскад только добавляется.
    """
    excluded = set(excluded_tags)
    if managed_bindings:
        excluded.update(binding_conflicts(base_config["inbounds"], managed_bindings))
    if excluded:
        base_config = base_config.copy()
        base_config["inbounds"] = [ib for ib in base_config["inbounds"] if ib.get("tag") not in excluded]

    if role in ("entry", "exit") and cascade_clients:
        cfg = base_config.copy()
        # Один служебный uuid на выходную ноду (конфиг строится per-node), поэтому
        # дубликат inbound_tag отображается на тот же uuid — first-wins безопасно.
        uuid_by_tag = {}
        for c in cascade_clients:
            uuid_by_tag.setdefault(c["inbound_tag"], c["uuid"])
        cfg["inbounds"] = [
            _inject_cascade_client(ib, uuid_by_tag[ib.get("tag")]) if ib.get("tag") in uuid_by_tag else ib
            for ib in cfg["inbounds"]
        ]
        base_config = cfg

    if role == "entry" and entry_routes:
        cfg = base_config.copy()

        # 1) outbounds: по одному на каждую комбинацию ноды, инбаунда и адреса.
        seen_outbounds = set()
        for route in entry_routes:
            tag = _route_outbound_tag(route)
            if tag not in seen_outbounds:
                cfg["outbounds"] = cfg["outbounds"] + [build_cascade_outbound(route)]
                seen_outbounds.add(tag)

        # 2) группировка route'ов по entry_inbound_tag (сохраняя порядок появления).
        groups = {}
        for route in entry_routes:
            groups.setdefault(route["entry_inbound_tag"], []).append(route)

        routing = cfg.setdefault("routing", {})
        has_balancer = False
        managed = set(managed_entry_tags)
        managed_rules = []
        for entry_tag, group in groups.items():
            # уникальные outbound-теги группы, сохраняя порядок.
            selector = []
            for route in group:
                out_tag = _route_outbound_tag(route)
                if out_tag not in selector:
                    selector.append(out_tag)

            if len(selector) > 1:
                bal_tag = cascade_balancer_tag(entry_tag)
                routing["balancers"] = routing.get("balancers", []) + [build_balancer(bal_tag, selector, strategy)]
                # Cascade routing rules are appended AFTER any pre-existing base rules.
                # xray matches rules top-to-bottom, first match wins — so the base config
                # must not carry an earlier rule matching a cascade entry_inbound_tag,
                # or this appended balancer/outbound rule would never be reached.
                routing["rules"] = routing.get("rules", []) + [build_balancer_rule(entry_tag, bal_tag)]
                has_balancer = True
            else:
                # одиночный exit на инбаунд — прежнее поведение.
                # Same append-after invariant applies (see comment above).
                rule = build_routing_rule(group[0])
                if entry_tag in managed:
                    managed_rules.append(rule)
                else:
                    routing["rules"] = routing.get("rules", []) + [rule]

        if managed_rules:
            # First-match routing: scope copies of the original blackhole policies
            # to managed entries, then claim all their other traffic. Original
            # rules retain their relative order for API, legacy and adjacent tags.
            deny_outbounds = {ob["tag"] for ob in cfg["outbounds"] if ob.get("protocol") == "blackhole"}
            base_rules = routing.get("rules", [])
            deny_rules = []
            for rule in base_rules:
                if rule.get("outboundTag") not in deny_outbounds:
                    continue
                applicable = managed.intersection(rule["inboundTag"]) if rule.get("inboundTag") else managed
                if applicable:
                    deny = {**rule, "inboundTag": sorted(applicable)}
                    deny.pop("ruleTag", None)
                    deny_rules.append(deny)
            routing["rules"] = deny_rules + managed_rules + base_rules

        # 3) observatory только для ping/load-стратегий и только если есть балансировщики.
        if has_balancer:
            if strategy == "leastPing":
                cfg["observatory"] = build_observatory()
                # subjectSelector prefix "CASCADE_OUT_" intentionally covers ALL cascade
                # outbounds on the node, including single-exit (non-balanced) ones —
                # accepted as harmless over-probing for v1.
            elif strategy == "leastLoad":
                cfg["burstObservatory"] = build_burst_observatory()
                # Same intentional over-probing rationale as observatory above.

        return cfg

    return base_config
