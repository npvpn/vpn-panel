"""Сквозная сборка самостоятельных endpoints в один клиентский документ."""

import json
from collections import defaultdict
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_subscription_bs_render import (
    FILE_TEMPLATE,
    BsContext,
    V2rayJsonConfig,
    V2rayShareLink,
    _host,
    _inbound,
    _Protocol,
    _ProxySettings,
    share,
)


def injection(ids=(1, 2), **kw):
    return {
        "injectHosts": [{"selector": {"type": "ids", "values": list(ids)}, "tagPrefix": "proxy", "selectFrom": "ALL"}],
        **kw,
    }


def scenario(
    monkeypatch,
    *,
    directive=None,
    template=None,
    conf=None,
    source_changes=None,
    source_b_network="grpc",
    recipient_changes=None,
    bs=None,
    subset=None,
    tags=None,
    per_tunnel=False,
    torrent=None,
):
    a = {
        **_host("same.example", node_ids=[1], remark="AU-1"),
        "id": 1,
        "sni": ["au1.example"],
        "port": 443,
        "is_hidden": True,
        "group_tag": "MAIN",
    }
    b = {
        **_host("same.example", node_ids=[1], remark="AU-2"),
        "id": 2,
        "sni": ["au2.example"],
        "port": 9443,
        "is_hidden": True,
        "group_tag": "MAIN",
    }
    r = {
        **_host("dummy.example", remark="Auto"),
        "id": 3,
        "host_injection": directive or injection(),
        "is_hidden": False,
        "group_tag": "MAIN",
    }
    for i, changes in (source_changes or {}).items():
        (a if i == 1 else b).update(changes)
    r.update(recipient_changes or {})
    inbound_a = _inbound()
    inbound_b = {**_inbound(), "network": source_b_network, "path": "/service", "pbk": "other-key"}
    monkeypatch.setattr(
        share.xray, "config", SimpleNamespace(inbounds_by_tag={"tcp": inbound_a, "grpc": inbound_b}), raising=False
    )
    monkeypatch.setattr(share.xray, "hosts", {"tcp": [a, r], "grpc": [b]}, raising=False)
    if conf is None:
        conf = V2rayJsonConfig(configs={1: deepcopy(template or FILE_TEMPLATE)}, default_id=1)
    p = _Protocol()
    output = share.process_inbounds_and_tags(
        {p: tags if tags is not None else ["tcp", "grpc"]},
        {p: _ProxySettings()},
        defaultdict(lambda: "<missing>", BOT_USERNAME="probe-bot"),
        conf,
        bs=bs,
        subset=subset,
        **({"per_tunnel": True} if per_tunnel else {}),
        torrent=torrent,
    )
    return conf, output


def endpoints(conf):
    return [o for o in conf.config[-1]["outbounds"] if o["protocol"] == "vless"]


def test_mixed_transports_sni_ports_and_same_address(monkeypatch):
    conf, _ = scenario(monkeypatch)
    assert len(conf.config) == 1
    a, b = endpoints(conf)
    assert [a["tag"], b["tag"]] == ["proxy", "proxy-2"]
    assert [a["settings"]["vnext"][0]["port"], b["settings"]["vnext"][0]["port"]] == [443, 9443]
    assert a["streamSettings"]["network"] == "tcp" and b["streamSettings"]["network"] == "grpc"
    assert a["streamSettings"]["realitySettings"]["serverName"] == "au1.example"
    assert b["streamSettings"]["realitySettings"]["serverName"] == "au2.example"
    assert "dummy.example" not in json.dumps(conf.config)


@pytest.mark.parametrize("changes", [{"is_disabled": True}, {"bot_usernames": ["foreign"]}])
def test_unavailable_source_is_not_injected(monkeypatch, changes):
    conf, _ = scenario(monkeypatch, source_changes={2: changes})
    assert len(endpoints(conf)) == 1


def test_information_placeholder_is_not_an_injection_source(monkeypatch):
    conf, _ = scenario(monkeypatch, source_changes={1: {"is_placeholder": True, "is_hidden": False}})

    assert len(endpoints(conf)) == 1
    assert endpoints(conf)[0]["settings"]["vnext"][0]["port"] == 9443
    assert conf.config[0]["outbounds"][0]["settings"]["vnext"][0]["address"] == "198.18.0.1"


@pytest.mark.parametrize("personal_host_ids", [frozenset(), frozenset({1})])
def test_torrent_on_one_source_stubs_whole_location(monkeypatch, personal_host_ids):
    """Блокировка ноды закрывает композицию и при персональном ограничении того же источника."""
    from app.subscription.torrent_context import TorrentContext

    torrent = TorrentContext(frozenset({9}), "Торрент", personal_host_ids)
    conf, _ = scenario(
        monkeypatch,
        torrent=torrent,
        source_changes={1: {"node_ids": [9]}, 2: {"node_ids": [2]}},
    )
    assert conf.config[0]["remarks"] == "Торрент"
    assert conf.config[0]["outbounds"] == [{"tag": "proxy", "protocol": "blackhole"}]


def test_torrent_on_the_recipient_node_stubs_whole_location(monkeypatch):
    """Нода получателя сборного профиля закрывает локацию до сборки источников."""
    from app.subscription.torrent_context import TorrentContext

    torrent = TorrentContext(frozenset({9}), "Торрент")
    conf, _ = scenario(
        monkeypatch,
        torrent=torrent,
        recipient_changes={"node_ids": [9]},
        source_changes={1: {"node_ids": [1]}, 2: {"node_ids": [2]}},
    )
    dumped = json.dumps(conf.config)
    assert conf.config[0]["remarks"] == "Торрент"
    assert conf.config[0]["outbounds"] == [{"tag": "proxy", "protocol": "blackhole"}]
    assert "same.example" not in dumped
    assert "au1.example" not in dumped
    assert "au2.example" not in dumped


def test_torrent_blocks_only_the_location_that_uses_the_node(monkeypatch):
    from app.subscription.torrent_context import TorrentContext

    blocked = _host("a.example", "b.example", node_ids=[1, 2], remark="Germany")
    other = _host("c.example", node_ids=[3], remark="Finland")
    inbound = _inbound()
    monkeypatch.setattr(share.xray, "config", SimpleNamespace(inbounds_by_tag={"tcp": inbound}), raising=False)
    monkeypatch.setattr(share.xray, "hosts", {"tcp": [blocked, other]}, raising=False)
    conf = V2rayJsonConfig(configs={1: deepcopy(FILE_TEMPLATE)}, default_id=1)
    protocol = _Protocol()
    share.process_inbounds_and_tags(
        {protocol: ["tcp"]},
        {protocol: _ProxySettings()},
        defaultdict(lambda: "<missing>", BOT_USERNAME="probe-bot"),
        conf,
        torrent=TorrentContext(frozenset({1}), "Торрент"),
    )
    assert [item["remarks"] for item in conf.config] == ["Торрент", "Finland"]
    assert "a.example" not in json.dumps(conf.config)
    assert "b.example" not in json.dumps(conf.config)


def test_bs_source_excluded_and_all_blocked_stub(monkeypatch):
    bs = BsContext(frozenset({1}), "BS limit")
    conf, _ = scenario(monkeypatch, bs=bs, source_changes={2: {"node_ids": [2]}})
    assert (
        len(endpoints(conf)) == 1
        and endpoints(conf)[0]["streamSettings"]["realitySettings"]["serverName"] == "au2.example"
    )
    conf, _ = scenario(monkeypatch, bs=bs)
    assert len(conf.config) == 1 and conf.config[0]["remarks"] == "BS limit"
    assert "same.example" not in json.dumps(conf.config)


def test_non_json_omits_composite_and_hidden(monkeypatch):
    conf, result = scenario(monkeypatch, conf=V2rayShareLink())
    assert result == []


def test_json_directive_removed_and_form_override(monkeypatch):
    template = {**deepcopy(FILE_TEMPLATE), "remnawave": injection((2,))}
    before = deepcopy(template)
    conf, _ = scenario(
        monkeypatch,
        template=template,
        recipient_changes={"host_injection": None},
        source_changes={1: {"host_injection": {"enabled": False}}, 2: {"host_injection": {"enabled": False}}},
    )
    assert len(endpoints(conf)) == 1
    assert "remnawave" not in conf.config[-1] and template == before
    conf, _ = scenario(
        monkeypatch,
        template=template,
        source_changes={1: {"host_injection": {"enabled": False}}, 2: {"host_injection": {"enabled": False}}},
    )
    assert len(endpoints(conf)) == 2


def test_groups_and_fallback_retarget_proxy_and_observe_backup(monkeypatch):
    directive = injection((1,))
    directive["injectHosts"].append(
        {"selector": {"type": "ids", "values": [2]}, "tagPrefix": "backup", "selectFrom": "ALL"}
    )
    template = deepcopy(FILE_TEMPLATE)
    template["routing"] = {"rules": [{"type": "field", "network": "tcp,udp", "outboundTag": "proxy"}]}
    template["observatory"] = {"subjectSelector": ["proxy"]}
    conf, _ = scenario(monkeypatch, directive=directive, template=template)
    assert conf.config[-1]["observatory"]["subjectSelector"] == ["proxy", "backup"]
    assert conf.config[-1]["routing"]["rules"][0]["balancerTag"] == "proxy-balancer"


def test_source_helpers_are_separate_and_not_balanced(monkeypatch):
    conf, _ = scenario(
        monkeypatch, source_changes={1: {"fragment_setting": "10-20,1-2,tlshello"}, 2: {"noise_setting": "rand:1-2"}}
    )
    proxy = endpoints(conf)
    helper_tags = [o["streamSettings"]["sockopt"]["dialerProxy"] for o in proxy]
    assert len(set(helper_tags)) == 2
    all_tags = {o["tag"] for o in conf.config[-1]["outbounds"]}
    assert set(helper_tags) <= all_tags
    assert not any(t.startswith("proxy") for t in helper_tags)


def test_collision_and_empty_do_not_fall_back_to_recipient(monkeypatch):
    directive = injection()
    directive["injectHosts"][0]["tagPrefix"] = "direct"
    conf, _ = scenario(monkeypatch, directive=directive)
    assert conf.config == []
    conf, _ = scenario(monkeypatch, directive=injection((999,)))
    assert conf.config == []


def test_own_endpoint_optin_and_self_selection_are_distinct(monkeypatch):
    conf, _ = scenario(monkeypatch, directive=injection((3, 1), addVirtualHostAsOutbound=True))
    assert [o["tag"] for o in endpoints(conf)] == ["proxy", "proxy-2"]
    assert endpoints(conf)[0]["settings"]["vnext"][0]["address"] == "dummy.example"


def test_effective_inbounds_are_checked_for_source_and_recipient(monkeypatch):
    conf, _ = scenario(monkeypatch, tags=["tcp"])
    assert len(endpoints(conf)) == 1
    conf, _ = scenario(monkeypatch, tags=["grpc"])
    assert conf.config == []


def test_pins_match_direct_source_and_injected_source_and_do_not_leak(monkeypatch):
    from app.subscription.address_context import AddressContext

    changes = {1: {"is_hidden": False, "address": ["a.example", "b.example"], "node_ids": [1, 2]}}
    conf, _ = scenario(monkeypatch, source_changes=changes, subset=AddressContext(user_id=1, pins={1: [2]}))
    direct, composite = conf.config
    assert direct["outbounds"][0]["settings"]["vnext"][0]["address"] == "b.example"
    assert endpoints(conf)[0]["settings"]["vnext"][0]["address"] == "b.example"
    next_user, _ = scenario(monkeypatch, source_changes=changes, subset=AddressContext(user_id=2, pins={1: [1]}))
    assert endpoints(next_user)[0]["settings"]["vnext"][0]["address"] == "a.example"


def test_recipient_pins_are_ignored_for_optin_own_endpoints(monkeypatch):
    from app.subscription.address_context import AddressContext

    conf, _ = scenario(
        monkeypatch,
        directive=injection((1,), addVirtualHostAsOutbound=True),
        recipient_changes={"address": ["r1.example", "r2.example"], "node_ids": [1, 2]},
        subset=AddressContext(user_id=1, pins={3: [2]}),
    )
    assert [o["settings"]["vnext"][0]["address"] for o in endpoints(conf)] == [
        "r1.example",
        "r2.example",
        "same.example",
    ]


def test_nested_host_expands_own_and_hidden_sources_under_outer_prefix(monkeypatch):
    nested = injection((1,), addVirtualHostAsOutbound=True)
    nested["injectHosts"][0].update(tagPrefix="inner", selectFrom="HIDDEN")
    outer = injection((2,))
    outer["injectHosts"][0]["selectFrom"] = "NOT_HIDDEN"
    conf, _ = scenario(monkeypatch, directive=outer, source_changes={2: {"host_injection": nested, "is_hidden": False}})
    auto = next(c for c in conf.config if c["remarks"] == "Auto")
    connections = [o for o in auto["outbounds"] if o["protocol"] == "vless"]
    assert [(o["tag"], o["settings"]["vnext"][0]["port"]) for o in connections] == [("proxy", 9443), ("proxy-2", 443)]
    assert auto["observatory"]["subjectSelector"] == ["proxy", "proxy-2"]


def test_virtual_source_expands_without_own_address_and_deduplicates_each_group(monkeypatch):
    for ids in ((2,), (1, 2), (2, 1)):
        conf, _ = scenario(
            monkeypatch, directive=injection(ids), source_changes={2: {"host_injection": injection((1,))}}
        )
        assert [o["settings"]["vnext"][0]["port"] for o in endpoints(conf)] == [443]


@pytest.mark.parametrize("blocked", [1, 2])
@pytest.mark.parametrize("restriction", [{"bot_usernames": ["other"]}, {"is_disabled": True}])
def test_nested_selection_cannot_cross_access_boundary(monkeypatch, blocked, restriction):
    changes = {1: {}, 2: {"host_injection": injection((1,))}}
    changes[blocked].update(restriction)
    conf, _ = scenario(monkeypatch, directive=injection((2,)), source_changes=changes)
    assert conf.config == []


def test_cycle_skips_only_back_edge(monkeypatch):
    conf, _ = scenario(
        monkeypatch, directive=injection((2,)), source_changes={2: {"host_injection": injection((3, 1))}}
    )
    assert [o["settings"]["vnext"][0]["port"] for o in endpoints(conf)] == [443]
    conf, _ = scenario(monkeypatch, directive=injection((2,)), source_changes={2: {"host_injection": injection((3,))}})
    assert conf.config == []


def test_inherited_manual_balancers_and_observers_survive_composition(monkeypatch):
    template = deepcopy(FILE_TEMPLATE)
    template["routing"] = {
        "balancers": [{"tag": "manual", "selector": ["proxy"], "strategy": {"type": "random"}}],
        "rules": [{"type": "field", "network": "tcp", "balancerTag": "manual"}],
    }
    template["observatory"] = {"subjectSelector": ["proxy"], "probeInterval": "41s"}
    conf, _ = scenario(monkeypatch, template=template)
    assert conf.config[-1]["routing"] == template["routing"]
    assert conf.config[-1]["observatory"] == template["observatory"]


@pytest.mark.parametrize("allow_trojan", [True, False])
def test_distinct_protocols_use_current_user_credentials(monkeypatch, allow_trojan):
    from app.subscription.host_candidates import compose_endpoints, prepare_candidates

    vless = _Protocol()

    # A hashable protocol key, like the production enum.
    class Trojan:
        name = "trojan"

    trojan = Trojan()
    receiver = {**_host("virtual.invalid"), "id": 3, "host_injection": injection()}
    source1 = {**_host("one.example"), "id": 1}
    source2 = {**_host("two.example"), "id": 2}
    for user_id in ("first-user", "second-user"):

        class Password:
            def model_dump(self):
                return {"password": user_id}

        candidates = prepare_candidates(
            {vless: ["tcp"], trojan: ["grpc"]},
            {vless: _ProxySettings(), **({trojan: Password()} if allow_trojan else {})},
            defaultdict(str, BOT_USERNAME="probe-bot"),
            inbounds_by_tag={
                "tcp": _inbound(),
                "grpc": {**_inbound(), "protocol": "trojan", "network": "grpc", "tls": "tls"},
            },
            hosts_by_tag={"tcp": [source1, receiver], "grpc": [source2]},
            is_json=True,
            template_for=lambda h: FILE_TEMPLATE,
        )
        selected, _, _, _ = compose_endpoints(next(c for c in candidates if c["host"]["id"] == 3), candidates)
        conf = V2rayJsonConfig(configs={1: deepcopy(FILE_TEMPLATE)}, default_id=1)
        conf.add_composed("mixed", selected)
        out = conf.config[0]["outbounds"]
        assert out[0]["settings"]["vnext"][0]["users"][0]["id"] == _ProxySettings().model_dump()["id"]
        if not allow_trojan:
            assert all(o["protocol"] != "trojan" for o in out)
            continue
        assert out[1]["settings"]["servers"][0]["password"] == user_id
        assert out[1]["protocol"] == "trojan"


@pytest.mark.parametrize("kind", ["route", "balancer", "fallback", "selector", "dialer", "proxy"])
def test_invalid_final_tag_graph_omits_only_composite(monkeypatch, kind):
    template = deepcopy(FILE_TEMPLATE)
    template["routing"] = {
        "rules": [],
        "balancers": [{"tag": "manual", "selector": ["proxy"], "strategy": {"type": "random"}}],
    }
    if kind == "route":
        template["routing"]["rules"].append({"type": "field", "network": "tcp", "outboundTag": "missing"})
    elif kind == "balancer":
        template["routing"]["rules"].append({"type": "field", "network": "tcp", "balancerTag": "missing"})
    elif kind == "fallback":
        template["routing"]["balancers"][0]["fallbackTag"] = "missing"
    elif kind == "selector":
        template["routing"]["balancers"][0]["selector"] = ["missing"]
    elif kind == "dialer":
        template["outbounds"][0]["streamSettings"] = {"sockopt": {"dialerProxy": "missing"}}
    else:
        template["outbounds"][0]["proxySettings"] = {"tag": "missing"}
    conf, _ = scenario(monkeypatch, template=template, source_changes={1: {"is_hidden": False}})
    # Ordinary source remains compatible; a broken composed document is not emitted.
    assert len(conf.config) == 1 and conf.config[0]["remarks"] == "AU-1"


def test_per_tunnel_retains_source_transport_and_fragment(monkeypatch):
    conf, _ = scenario(monkeypatch, per_tunnel=True, source_changes={2: {"fragment_setting": "10-20,1-2,tlshello"}})
    profiles = json.loads(conf.render())
    assert len(profiles) == 2
    for profile in profiles:
        assert [(entry["protocol"], entry["listen"], entry["port"]) for entry in profile["inbounds"]] == [
            ("socks", "127.0.0.1", 10808),
            ("http", "127.0.0.1", 10809),
        ]
        assert profile["inbounds"][0]["settings"]["udp"] is True
        assert profile["routing"]["rules"] == [
            *FILE_TEMPLATE["routing"]["rules"],
            {"type": "field", "network": "tcp,udp", "outboundTag": profile["outbounds"][0]["tag"]},
        ]
    first, second = profiles
    assert first["remarks"] != second["remarks"]
    assert first["outbounds"][1:] == FILE_TEMPLATE["outbounds"]
    proxy, helper, *auxiliary = second["outbounds"]
    assert auxiliary == FILE_TEMPLATE["outbounds"]
    assert proxy["streamSettings"]["realitySettings"]["serverName"] == "au2.example"
    assert proxy["streamSettings"]["sockopt"]["dialerProxy"] == helper["tag"]
    assert helper["settings"]["fragment"]["length"] == "10-20"


def test_per_tunnel_respects_bot_access(monkeypatch):
    conf, _ = scenario(monkeypatch, per_tunnel=True, source_changes={2: {"bot_usernames": ["foreign"]}})
    assert len(conf.config) == 1
    assert "au2.example" not in json.dumps(conf.config)


@pytest.mark.parametrize("per_tunnel", [False, True])
@pytest.mark.parametrize("network", ["xhttp", "splithttp", "grpc"])
def test_vless_flow_in_subscriptions(monkeypatch, per_tunnel, network):
    user_settings = _ProxySettings().model_dump()
    monkeypatch.setattr(_ProxySettings, "model_dump", lambda _self: {**user_settings, "flow": "xtls-rprx-vision"})
    conf, _ = scenario(monkeypatch, per_tunnel=per_tunnel, source_b_network=network)
    proxy_users = [
        outbound["settings"]["vnext"][0]["users"][0]
        for profile in json.loads(conf.render())
        for outbound in profile["outbounds"]
        if outbound["protocol"] == "vless"
    ]
    tcp_user, other_user = proxy_users
    assert tcp_user["flow"] == "xtls-rprx-vision"
    if network == "grpc":
        assert other_user["flow"] is None
    else:
        assert "flow" not in other_user


def test_probe_includes_every_own_address_and_only_allowed_injected_sources(monkeypatch):
    class NoPersonalSelection:
        def pick(self, *args, **kwargs):
            pytest.fail("Probe applied personal address selection")

    conf, _ = scenario(
        monkeypatch,
        per_tunnel=True,
        directive=injection((2,), addVirtualHostAsOutbound=True),
        recipient_changes={"address": ["nl04.test", "nl05.test"]},
        subset=NoPersonalSelection(),
    )
    addresses = [entry["outbounds"][0]["settings"]["vnext"][0]["address"] for entry in conf.config]
    assert addresses == ["nl04.test", "nl05.test", "same.example"]
    assert len({entry["remarks"] for entry in conf.config}) == 3


def test_inject_only_location_uses_panel_names_in_probe_subscription(monkeypatch):
    kwargs = {
        "recipient_changes": {"address": [], "node_ids": [], "remark": "Нидерланды"},
        "source_changes": {
            1: {"remark": "Нидерланды Inject 1"},
            2: {"remark": "Нидерланды Inject 2", "address": ["same.example", "other.example"]},
        },
    }
    ordinary, _ = scenario(monkeypatch, **kwargs)
    probe, _ = scenario(monkeypatch, per_tunnel=True, **kwargs)

    assert [profile["remarks"] for profile in ordinary.config] == ["Нидерланды"]
    assert [profile["remarks"] for profile in probe.config] == [
        "Нидерланды Inject 1",
        "Нидерланды Inject 2 · same.example",
        "Нидерланды Inject 2 · other.example",
    ]


@pytest.mark.parametrize("balancing", [None, {}])
def test_inject_only_without_explicit_strategy_routes_proxy_in_both_subscriptions(monkeypatch, balancing):
    directive = injection()
    directive["injectHosts"][0].update(tagPrefix="edge", selectFrom="HIDDEN")
    template = deepcopy(FILE_TEMPLATE)
    template["routing"] = {"rules": [{"type": "field", "domain": ["domain:example.org"], "outboundTag": "proxy"}]}
    kwargs = {
        "directive": directive,
        "template": template,
        "recipient_changes": {
            "address": [],
            "node_ids": [],
            "balancer_nodes_source": "selected",
            "balancing": balancing,
        },
    }

    ordinary, _ = scenario(monkeypatch, **kwargs)
    probe, _ = scenario(monkeypatch, per_tunnel=True, **kwargs)

    assert len(ordinary.config) == 1
    ordinary_routing = ordinary.config[0]["routing"]
    assert ordinary_routing["rules"][0]["balancerTag"] == ordinary_routing["balancers"][0]["tag"]
    assert len(probe.config) == 2
    for profile in probe.config:
        rule = profile["routing"]["rules"][0]
        assert rule["domain"] == ["domain:example.org"]
        assert rule["outboundTag"] == profile["outbounds"][0]["tag"]
        assert rule["outboundTag"].startswith("edge")
        assert "balancers" not in profile["routing"]


def test_probe_inherits_location_document_and_routes_to_one_tunnel(monkeypatch):
    directive = injection((1,))
    directive["injectHosts"].append(
        {"selector": {"type": "ids", "values": [2]}, "selectFrom": "ALL", "tagPrefix": "backup"}
    )
    location = {
        **deepcopy(FILE_TEMPLATE),
        "dns": {"servers": ["localhost"]},
        "log": {"loglevel": "error"},
        "inbounds": [{"tag": "local", "protocol": "socks", "port": 1080, "listen": "127.0.0.2"}],
        "routing": {
            "domainStrategy": "IPIfNonMatch",
            "rules": [
                {"type": "field", "domain": ["domain:local.example"], "outboundTag": "direct"},
                {"type": "field", "domain": ["domain:blocked.example"], "outboundTag": "block"},
                {"type": "field", "domain": ["domain:backup.example"], "outboundTag": "backup"},
                {"type": "field", "network": "tcp,udp", "balancerTag": "vpn"},
            ],
            "balancers": [{"tag": "vpn", "selector": ["proxy"], "fallbackTag": "backup"}],
        },
        "observatory": {"subjectSelector": ["backup"], "probeInterval": "41s"},
    }
    before = deepcopy(location)
    conf = V2rayJsonConfig(configs={1: deepcopy(FILE_TEMPLATE), 2: location}, default_id=1)

    scenario(monkeypatch, conf=conf, directive=directive, recipient_changes={"client_config_id": 2}, per_tunnel=True)

    assert len(conf.config) == 2
    for profile, tag, sni in zip(conf.config, ("proxy", "backup"), ("au1.example", "au2.example")):
        for key in ("dns", "log", "inbounds"):
            assert profile[key] == location[key]
        assert profile["routing"]["domainStrategy"] == "IPIfNonMatch"
        assert profile["routing"]["rules"] == [
            *location["routing"]["rules"][:2],
            {**location["routing"]["rules"][2], "outboundTag": tag},
            {"type": "field", "network": "tcp,udp", "outboundTag": tag},
        ]
        assert not profile["routing"].get("balancers")
        proxy, *auxiliary = profile["outbounds"]
        assert proxy["tag"] == tag
        assert proxy["streamSettings"]["realitySettings"]["serverName"] == sni
        assert auxiliary == location["outbounds"]
        assert profile["observatory"] == {"subjectSelector": [tag], "probeInterval": "41s"}
    assert location == before


def test_probe_with_bundled_template_keeps_proxy_listeners_local(monkeypatch):
    template = json.loads((Path(__file__).parents[1] / "app/templates/v2ray/default.json").read_text())
    conf, _ = scenario(monkeypatch, template=template, per_tunnel=True)

    for profile in conf.config:
        assert profile["inbounds"] == [{**inbound, "listen": "127.0.0.1"} for inbound in template["inbounds"]]
        assert profile["dns"] == template["dns"]
    assert len(conf.config) == 2


def test_probe_avoids_template_and_participant_tag_collisions(monkeypatch):
    template = deepcopy(FILE_TEMPLATE)
    template["outbounds"].extend([{"tag": "proxy", "protocol": "freedom"}, {"tag": "_dialer", "protocol": "freedom"}])
    directive = injection()
    directive["injectHosts"][0]["tagPrefix"] = "dialer"
    conf, _ = scenario(
        monkeypatch,
        template=template,
        directive=directive,
        per_tunnel=True,
        source_changes={1: {"fragment_setting": "10-20,1-2,tlshello"}},
    )

    assert len(conf.config) == 2
    vpn, helper, *auxiliary = conf.config[0]["outbounds"]
    assert vpn["tag"] == "dialer"
    assert helper["tag"] not in {"dialer", "dialer-2", "proxy", "_dialer"}
    assert vpn["streamSettings"]["sockopt"]["dialerProxy"] == helper["tag"]
    assert auxiliary == template["outbounds"]


@pytest.mark.parametrize("broken", [{"routing": {"rules": None}}, {"outbounds": None}])
def test_probe_isolates_malformed_location_document(monkeypatch, caplog, broken):
    conf = V2rayJsonConfig(configs={1: deepcopy(FILE_TEMPLATE), 2: broken}, default_id=1)
    scenario(
        monkeypatch,
        conf=conf,
        recipient_changes={"client_config_id": 2},
        source_changes={1: {"is_hidden": False}},
        per_tunnel=True,
    )

    assert [profile["remarks"] for profile in conf.config] == ["AU-1"]
    assert "Host 3: invalid_probe_template" in caplog.text


def test_probe_remarks_distinguish_reused_sources_and_identical_names(monkeypatch):
    conf, _ = scenario(
        monkeypatch,
        per_tunnel=True,
        source_changes={1: {"is_hidden": False, "remark": "Inject"}, 2: {"remark": "Inject"}},
    )
    names = [profile["remarks"] for profile in conf.config]

    assert len(set(names)) == len(names) == 3
    assert all(name.startswith("Inject · ") for name in names)
    assert sum("Auto" in name for name in names) == 2


def test_probe_checks_reused_source_once(monkeypatch):
    directive = injection((2,))
    directive["injectHosts"].append({**directive["injectHosts"][0], "tagPrefix": "backup"})
    conf, _ = scenario(monkeypatch, per_tunnel=True, directive=directive)
    assert len(conf.config) == 1


def test_recipient_tunnel_pin_keeps_selected_source_transport(monkeypatch):
    from app.subscription.address_context import AddressContext

    subset = AddressContext(user_id=7, enabled=True, tunnel_pins={3: {(2, 1)}})
    conf, _ = scenario(monkeypatch, subset=subset, source_changes={2: {"entry_node_ids": {"same.example": 1}}})
    assert len(endpoints(conf)) == 1
    assert endpoints(conf)[0]["streamSettings"]["realitySettings"]["serverName"] == "au2.example"
    conf, _ = scenario(monkeypatch, subset=subset, source_changes={2: {"bot_usernames": ["foreign"]}})
    assert len(endpoints(conf)) == 1
    assert endpoints(conf)[0]["streamSettings"]["realitySettings"]["serverName"] == "au1.example"


def test_tunnel_pin_preserves_manual_routing_tags(monkeypatch):
    from app.subscription.address_context import AddressContext

    directive = injection((1,))
    directive["injectHosts"].append(
        {"selector": {"type": "ids", "values": [2]}, "selectFrom": "ALL", "tagPrefix": "backup"}
    )
    template = deepcopy(FILE_TEMPLATE)
    template["routing"] = {
        "balancers": [{"tag": "manual", "selector": ["proxy"], "fallbackTag": "backup"}],
        "rules": [{"type": "field", "network": "tcp,udp", "balancerTag": "manual"}],
    }
    conf, _ = scenario(
        monkeypatch,
        directive=directive,
        template=template,
        subset=AddressContext(user_id=1, tunnel_pins={3: {(2, 7)}}),
        source_changes={2: {"entry_node_ids": {"same.example": 7}}},
    )
    assert len(conf.config) == 1
    assert {o["tag"] for o in endpoints(conf)} == {"proxy", "backup"}
    assert {o["streamSettings"]["realitySettings"]["serverName"] for o in endpoints(conf)} == {"au2.example"}


def test_probe_transport_stays_stable_across_reads(monkeypatch):
    import tests.test_host_injection_subscription as module

    inbound = {**_inbound(), "sids": ["ff", "aa"]}
    monkeypatch.setattr(module, "_inbound", lambda: inbound)
    changes = {
        2: {
            "address": ["*.proxy.example"],
            "sni": ["*.edge.example", "z.example"],
            "host": ["z.example", "a.example"],
            "port": "8443,443",
            "random_user_agent": True,
        }
    }
    first, _ = scenario(monkeypatch, per_tunnel=True, source_changes=changes)
    second, _ = scenario(monkeypatch, per_tunnel=True, source_changes=changes)
    assert first.config == second.config
    proxy = first.config[1]["outbounds"][0]
    assert proxy["streamSettings"]["realitySettings"]["shortId"] == "aa"
    assert proxy["settings"]["vnext"][0]["address"].endswith(".proxy.example")


def test_probe_keeps_reachable_source_when_recipient_is_blocked(monkeypatch):
    conf, _ = scenario(
        monkeypatch,
        per_tunnel=True,
        bs=BsContext(frozenset({1}), "BS limit"),
        recipient_changes={"node_ids": [1]},
        source_changes={2: {"node_ids": [2]}},
        directive=injection(addVirtualHostAsOutbound=True),
    )
    assert len(conf.config) == 1
    assert conf.config[0]["outbounds"][0]["streamSettings"]["realitySettings"]["serverName"] == "au2.example"


def test_personal_torrent_keeps_other_composite_source(monkeypatch):
    from app.subscription.torrent_context import TorrentContext

    conf, _ = scenario(monkeypatch, torrent=TorrentContext(frozenset(), "Торрент", frozenset({1})))
    assert [o["streamSettings"]["realitySettings"]["serverName"] for o in endpoints(conf)] == ["au2.example"]


def test_personal_restriction_keeps_explicit_second_tag(monkeypatch):
    from app.subscription.torrent_context import TorrentContext

    template = deepcopy(FILE_TEMPLATE)
    template["routing"]["rules"].insert(0, dict(type="field", domain=["example.org"], outboundTag="proxy-2"))
    conf, _ = scenario(monkeypatch, template=template, torrent=TorrentContext(frozenset(), "blocked", frozenset({1})))
    assert endpoints(conf)[0]["tag"] == "proxy-2"


@pytest.mark.parametrize("keep_other_balancer", [False, True])
def test_personal_restriction_denies_routes_to_emptied_manual_balancer(monkeypatch, keep_other_balancer):
    """Маршруты к опустевшему балансировщику ведут в blackhole, доступный источник остаётся."""
    from app.subscription.torrent_context import TorrentContext

    template = deepcopy(FILE_TEMPLATE)
    remaining = {"tag": "remaining", "selector": ["proxy"], "strategy": {"type": "random"}}
    allowed_rule = {"type": "field", "network": "tcp", "outboundTag": "proxy"}
    if keep_other_balancer:
        allowed_rule.pop("outboundTag")
        allowed_rule["balancerTag"] = remaining["tag"]
    blocked_rule = {"type": "field", "domain": ["blocked.example"], "balancerTag": "second-only"}
    template["routing"] = {
        "balancers": [
            {"tag": "second-only", "selector": ["proxy-2"], "fallbackTag": "direct"},
            *([remaining] if keep_other_balancer else []),
        ],
        "rules": [blocked_rule, allowed_rule],
    }

    conf, _ = scenario(monkeypatch, template=template, torrent=TorrentContext(frozenset(), "blocked", frozenset({2})))

    assert len(conf.config) == 1
    profile = conf.config[0]
    assert [o["tag"] for o in endpoints(conf)] == ["proxy"]
    assert "au2.example" not in json.dumps(profile)
    rewritten_rule, unchanged_rule = profile["routing"]["rules"]
    assert unchanged_rule == allowed_rule
    assert rewritten_rule["domain"] == blocked_rule["domain"]
    assert "balancerTag" not in rewritten_rule
    deny = next(o for o in profile["outbounds"] if o["tag"] == rewritten_rule["outboundTag"])
    assert deny["protocol"] == "blackhole"
    assert profile["routing"].get("balancers", []) == ([remaining] if keep_other_balancer else [])


def test_denied_source_rewrites_template_proxy_references(monkeypatch):
    """Шаблонные цепочки закрываются, второй разрешённый маршрут остаётся."""
    from app.subscription.torrent_context import TorrentContext

    template = deepcopy(FILE_TEMPLATE)
    template["outbounds"].extend(
        [
            dict(tag="chain", protocol="freedom", proxySettings={"tag": "proxy-2"}),
            dict(tag="dial", protocol="freedom", streamSettings={"sockopt": {"dialerProxy": "proxy-2"}}),
        ]
    )
    conf, _ = scenario(monkeypatch, template=template, torrent=TorrentContext(frozenset(), "", frozenset({2})))
    assert len(conf.config) == 1
    out = {o["tag"]: o for o in conf.config[0]["outbounds"]}
    deny = out["chain"]["proxySettings"]["tag"]
    assert out["dial"]["streamSettings"]["sockopt"]["dialerProxy"] == deny
    assert out[deny]["protocol"] == "blackhole"
    assert out["proxy"]["protocol"] == "vless"


def test_denial_tag_avoids_allowed_prefix(monkeypatch):
    """Служебный blackhole не должен попадать в выборку разрешённого префикса."""
    from app.subscription.torrent_context import TorrentContext

    prefix = "__npvpn_torrent_denied"
    directive = injection()
    directive["injectHosts"][0]["tagPrefix"] = prefix
    template = deepcopy(FILE_TEMPLATE)
    template["routing"] = {"rules": [dict(type="field", network="tcp", outboundTag=prefix + "-2")]}
    conf, _ = scenario(
        monkeypatch, directive=directive, template=template, torrent=TorrentContext(frozenset(), "", frozenset({2}))
    )
    assert len(conf.config) == 1
    assert endpoints(conf)[0]["tag"] == prefix
    assert not conf.config[0]["routing"]["rules"][0]["outboundTag"].startswith(prefix)


@pytest.mark.parametrize("blocked_id", [1, 2])
def test_nested_personal_restriction_covers_source_and_parent(monkeypatch, blocked_id):
    from app.subscription.torrent_context import TorrentContext

    conf, _ = scenario(
        monkeypatch,
        directive=injection((2,)),
        source_changes={2: {"host_injection": injection((1,))}},
        torrent=TorrentContext(frozenset(), "Торрент", frozenset({blocked_id})),
    )
    assert conf.config[0]["remarks"] == "Торрент"
    assert "same.example" not in json.dumps(conf.config)


def test_nested_leaf_preserves_bs_limit_and_tunnel_pin(monkeypatch):
    from app.subscription.address_context import AddressContext

    changes = {
        1: {"address": ["one.example", "two.example"], "entry_node_ids": {"one.example": 1, "two.example": 2}},
        2: {"host_injection": injection((1,)), "node_ids": [3]},
    }
    conf, _ = scenario(
        monkeypatch, directive=injection((2,)), source_changes=changes, bs=BsContext(frozenset({1}), "BS limit")
    )
    assert conf.config[0]["remarks"] == "BS limit"
    conf, _ = scenario(
        monkeypatch,
        directive=injection((2,)),
        source_changes=changes,
        subset=AddressContext(user_id=7, enabled=True, tunnel_pins={3: {(1, 2)}}),
    )
    assert [o["settings"]["vnext"][0]["address"] for o in endpoints(conf)] == ["two.example"]


@pytest.mark.parametrize("ids", [(1, 2), (2, 1)])
@pytest.mark.parametrize("node_block", [True, False])
def test_nested_restrictions_do_not_depend_on_source_order(monkeypatch, ids, node_block):
    from app.subscription.torrent_context import TorrentContext

    nodes, hosts = ({9}, set()) if node_block else (set(), {2})
    conf, _ = scenario(
        monkeypatch,
        directive=injection(ids),
        source_changes={2: {"host_injection": injection((1,)), "node_ids": [9]}},
        torrent=TorrentContext(frozenset(nodes), "Торрент", frozenset(hosts)),
    )
    if node_block:
        assert conf.config[0]["remarks"] == "Торрент"
        assert "same.example" not in json.dumps(conf.config)
    else:
        assert [o["settings"]["vnext"][0]["port"] for o in endpoints(conf)] == [443]
