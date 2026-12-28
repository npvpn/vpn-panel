from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

# Load the panel test harness before importing ORM models and Xray operations.
from tests.test_host_balancing_db import db as _load_panel  # noqa: F401

# isort: split
from app.db.models import Base, CascadeRoute, ManagedRoute, Node, ProxyInbound
from app.models.managed_routes import RouteCommand
from app.services import managed_routes as service
from app.xray.cascade_config import cascade_config
from app.xray.node import NodeAPIError, ReSTXRayNode
from app.xray.operations import _cascade_kwargs


class Config(dict):
    @property
    def inbounds_by_tag(self):
        return {ib["tag"]: ib for ib in self["inbounds"]}

    def copy(self):
        return deepcopy(self)


@pytest.fixture
def lab(tmp_path, monkeypatch):
    cfg = Config(
        inbounds=[
            dict(
                tag=t,
                port=p,
                protocol="vless",
                streamSettings=dict(
                    security="reality", realitySettings=dict(privateKey="key", serverNames=["example.org"])
                ),
            )
            for t, p in zip(("ru1", "ru2", "ru3", "nl", "de"), range(4001, 4006), strict=True)
        ],
        outbounds=[],
    )
    monkeypatch.setattr(service.xray, "config", cfg, raising=False)
    monkeypatch.setattr(
        service.xray, "core", SimpleNamespace(get_x25519=lambda **_: {"public_key": "pk"}), raising=False
    )
    factory = sessionmaker(create_engine(f"sqlite:///{tmp_path}/panel.db"))
    Base.metadata.create_all(factory.kw["bind"])
    with factory.begin() as s:
        tags = {t: ProxyInbound(tag=t) for t in cfg.inbounds_by_tag}
        for i, t in [(1, ["ru1", "ru2", "ru3"]), (2, ["nl"]), (3, ["de"])]:
            s.add(
                Node(
                    id=i,
                    address=f"192.0.2.{i}",
                    name=f"n{i}",
                    port=62050,
                    api_port=62051,
                    inbounds=[tags[k] for k in t],
                    status="connected",
                    role="entry" if i == 1 else "exit",
                    cascade_params={"uuid": "uuid"},
                    control_session_id="session",
                )
            )
    states, journal, restarts, blocked = {}, {}, [], {}
    owners = dict.fromkeys(range(4001, 4006), "xray")

    def rpc(node_id, path, **body):
        if path == "/":
            return {"capabilities": {"managed_routes": 2}}
        if path.endswith("/xray-listener"):
            return {"listening": True}
        if path.endswith("/status"):
            rid = body["route_id"]
            state = states.get(
                rid,
                dict(route_id=rid, revision=0, enabled=False, listen_port=None, listen_address=None, destination=None),
            )
            return dict(state, listener=owners[body["listen_port"]], backend="up" if state["enabled"] else "unknown")
        assert path.endswith("/apply")
        key, rid, port = body["operation_id"], body["route_id"], body["listen_port"]
        if key in journal:
            old, result = journal[key]
            assert old == body
            return result
        assert body["expected_revision"] == states.get(rid, {}).get("revision", 0)
        if blocked.get(port) == "reject":
            result = dict(
                operation_id=key, revision=body["expected_revision"], outcome="rejected", detail="backend down"
            )
        else:
            assert owners[port] in ("down", "up")
            owners[port] = "up" if body["enabled"] else "down"
            states[rid] = {k: body[k] for k in ("enabled", "listen_port", "listen_address", "destination", "route_id")}
            states[rid]["revision"] = body["expected_revision"] + 1
            result = dict(operation_id=key, revision=states[rid]["revision"], outcome="applied", detail="ok")
        journal[key] = (dict(body), result)
        if blocked.pop("lost", None):
            raise NodeAPIError(0, "lost reply")
        return result

    peers = {}
    for i in (1, 2, 3):
        transport = object.__new__(ReSTXRayNode)
        transport.address, transport.port, transport.api_port = f"192.0.2.{i}", 62050, 62051
        transport._node_cert, transport._session_id = "cert", "session"
        monkeypatch.setattr(transport, "pilot_request", lambda session_id, path, n=i, **kw: rpc(n, path, **kw))
        peers[i] = transport
    monkeypatch.setattr(service.xray, "nodes", peers, raising=False)
    svc = service.ManagedRoutes(factory, 1)

    def restart(node_id, peer, *, required=None):
        with factory() as s:
            kwargs = _cascade_kwargs(s, s.get(Node, node_id))
            restarts.append((node_id, kwargs))
            if node_id == 1:
                for ib in cfg["inbounds"][:3]:
                    tag, port = ib["tag"], ib["port"]
                    if tag not in kwargs.get("excluded_tags", []):
                        assert owners[port] in ("down", "xray")
                        owners[port] = "xray"
                    elif owners[port] == "xray":
                        owners[port] = "down"

    monkeypatch.setattr(svc, "_restart", restart)

    def cmd(tag="ru1", mode="haproxy", target=2, rev=0, enabled=True):
        return RouteCommand(
            operation_id=uuid4(),
            expected_revision=rev,
            entry_inbound_tag=tag,
            mode=mode,
            exit_node_id=target,
            exit_inbound_tag={2: "nl", 3: "de"}[target],
            enabled=enabled,
        )

    return SimpleNamespace(**locals())


def test_independent_haproxy_and_cascade_projection(lab):
    a = lab.svc.apply(lab.cmd(), "operator").routes[0]
    b = lab.svc.apply(lab.cmd("ru2", target=3), "operator").routes[1]
    result = lab.svc.apply(lab.cmd("ru3", "xray"), "operator")
    assert [r.status for r in result.routes] == ["active"] * 3
    assert a.id != b.id
    assert lab.owners[4001] == lab.owners[4002] == "up" and lab.owners[4003] == "xray"
    exit_cfg, entry_cfg = lab.restarts[-2:]
    assert exit_cfg[1]["cascade_clients"] == [{"inbound_tag": "nl", "uuid": "uuid"}]
    config = cascade_config(lab.cfg, **entry_cfg[1])
    assert [r["tag"] for r in config["inbounds"]] == ["ru3", "nl", "de"]
    assert config["routing"]["rules"][-1]["inboundTag"] == ["ru3"]
    old = len(lab.restarts)
    req = lab.cmd(target=3, rev=1)
    view = lab.svc.apply(req, "operator")
    assert [r.revision for r in view.routes] == [2, 1, 1]
    assert len(lab.restarts) == old and lab.owners[4002] == "up"
    assert lab.svc.apply(req, "operator").routes == view.routes
    with pytest.raises(HTTPException, match="UUID"):
        lab.svc.apply(req.model_copy(update={"enabled": False}), "operator")


def test_failed_handoff_restores_previous_xray(lab):
    lab.blocked[4001] = "reject"
    view = lab.svc.apply(lab.cmd(), "operator").routes[0]
    assert view.status == "error" and view.revision == 0 and view.pending_command is None
    assert lab.owners[4001] == "xray" and not view.enabled
    assert not lab.restarts[-1][1].get("excluded_tags")


def test_external_and_legacy_refused_without_restarting(lab):
    lab.owners[4001] = "external"
    view = lab.svc.apply(lab.cmd(), "operator").routes[0]
    assert view.revision == 0 and view.status == "error" and not lab.restarts
    with lab.factory.begin() as s:
        s.add(CascadeRoute(entry_node_id=1, exit_node_id=2, entry_inbound_tag="ru2", cascade_inbound_tag="nl"))
    with pytest.raises(HTTPException, match="каскаду"):
        lab.svc.apply(lab.cmd("ru2"), "operator")
    assert not lab.journal


def test_lost_reply_resumes_original_candidate(lab):
    req = lab.cmd()
    lab.blocked["lost"] = True
    pending = lab.svc.apply(req, "operator").routes[0]
    assert pending.status == "pending" and pending.pending_command == req
    with pytest.raises(HTTPException, match="предыдущей"):
        lab.svc.apply(lab.cmd(), "operator")
    done = lab.svc.apply(req, "another").routes[0]
    assert done.status == "active" and done.revision == 1 and len(lab.journal) == 1


def test_switch_to_xray_and_disable(lab):
    lab.svc.apply(lab.cmd(), "op")
    view = lab.svc.apply(lab.cmd(mode="xray", target=3, rev=1), "op").routes[0]
    assert view.status == "active" and view.mode == "xray" and lab.owners[4001] == "xray"
    assert view.previous.mode == "haproxy" and view.previous.exit_node_id == 2
    disabled = lab.svc.apply(lab.cmd(mode="xray", target=3, rev=2, enabled=False), "op").routes[0]
    assert disabled.status == "disabled" and disabled.revision == 3
    with lab.factory() as db:
        row = db.scalar(select(ManagedRoute))
        assert row.xray_excluded and row.xray_exit_node_id is None
        assert lab.owners[4001] == "down"


def test_concurrent_command_refused_during_handoff(lab, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    entered, release = Event(), Event()
    restart = lab.svc._restart

    def paused(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return restart(*args, **kwargs)

    monkeypatch.setattr(lab.svc, "_restart", paused)
    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(lab.svc.apply, lab.cmd(), "op")
        try:
            assert entered.wait(5)
            with pytest.raises(HTTPException, match="занята"):
                lab.svc.apply(lab.cmd(), "op")
        finally:
            release.set()
        assert task.result().routes[0].revision == 1


def test_registered_routes_guard_legacy_edits_and_allow_retirement(lab):
    from app.models.node import NodeModify
    from app.services.route_node_changes import RouteNodeConflict, check_node_edit, release_disabled_routes

    lab.svc.apply(lab.cmd(), "op")
    with lab.factory.begin() as s:
        with pytest.raises(RouteNodeConflict):
            check_node_edit(s, s.get(Node, 1), NodeModify(inbounds=["ru3"]))
        with pytest.raises(RouteNodeConflict):
            release_disabled_routes(s, 2)
        check_node_edit(s, s.get(Node, 1), NodeModify(name="new label"))
    lab.svc.apply(lab.cmd(rev=1, enabled=False), "op")
    with lab.factory.begin() as s:
        with pytest.raises(RouteNodeConflict, match="другой выход"):
            release_disabled_routes(s, 2)
        release_disabled_routes(s, 1)
        assert not s.scalar(select(ManagedRoute))


def test_node_policy_rejection_does_not_hold_route_slot(lab, monkeypatch):
    def outside_policy(*_):
        raise NodeAPIError(422, "outside policy")

    monkeypatch.setattr(lab.svc, "_state", outside_policy)
    view = lab.svc.apply(lab.cmd(), "op").routes[0]
    assert view.status == "error" and view.pending_command is None and not lab.restarts


def test_cascade_attestation_failure_compensates_haproxy(lab, monkeypatch):
    lab.svc.apply(lab.cmd(), "op")
    real = lab.svc._attest

    def fail(peer, destination, *, cascade=False):
        if cascade:
            raise service.Rejected("service UUID missing")
        return real(peer, destination)

    monkeypatch.setattr(lab.svc, "_attest", fail)
    view = lab.svc.apply(lab.cmd(mode="xray", target=3, rev=1), "op").routes[0]
    assert view.status == "error" and view.mode == "haproxy" and view.revision == 1
    assert lab.owners[4001] == "up" and view.pending_command is None


def test_old_entry_refuses_before_mutation(lab, monkeypatch):
    node = lab.peers[1]
    monkeypatch.setattr(node, "pilot_request", lambda *a, **kw: {"capabilities": {"haproxy_pilot": 1}})
    assert not lab.svc.status().supported
    with pytest.raises(HTTPException, match="не поддерживает"):
        lab.svc.apply(lab.cmd(), "op")
    with lab.factory() as s:
        assert not s.scalar(select(ManagedRoute))


def test_sudo_route_contract(lab, monkeypatch):
    import importlib.util
    import sys
    from pathlib import Path

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.models.admin import Admin

    def load(name):
        spec = importlib.util.spec_from_file_location(
            f"app.routers.{name}", Path(__file__).parents[1] / "app" / "routers" / f"{name}.py"
        )
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, module)
        spec.loader.exec_module(module)
        return module

    pilot = load("haproxy_pilot")
    route = load("managed_routes")
    app = FastAPI()
    app.include_router(route.router)
    monkeypatch.setattr(route, "ManagedRoutes", lambda *a: lab.svc)
    monkeypatch.setattr(Admin, "get_admin", lambda token, db: Admin(username="operator", is_sudo=token == "sudo"))

    # Operator auth closes its own session before the RPC starts.
    monkeypatch.setattr(pilot, "GetDB", lab.factory)
    path = "/api/node/1/routes"
    req = lab.cmd().model_dump(mode="json")
    with TestClient(app) as client:
        for method, kwargs in [(client.get, {}), (client.post, {"json": req})]:
            assert method(path, **kwargs).status_code == 401
            assert method(path, headers={"Authorization": "Bearer user"}, **kwargs).status_code == 403
        assert not lab.journal
        headers = {"Authorization": "Bearer sudo"}
        assert client.get(path, headers=headers).json()["supported"]
        assert client.post(path, headers=headers, json={**req, "enabled": "False"}).status_code == 422
        result = client.post(path, headers=headers, json=req)
        assert result.status_code == 200 and result.json()["routes"][0]["status"] == "active"


@pytest.mark.parametrize(
    "network,protocol,listen,port",
    [
        ("quic", "vless", None, 4010),
        ("kcp", "vmess", None, 4010),
        ("hysteria", "hysteria", None, 4010),
        ("raw", "wireguard", None, 4010),
        ("tcp", "vless", "127.0.0.1", 4010),
        ("ws", "vless", None, 62051),
        ("udp", "shadowsocks", None, 4010),
        ("tcp", "dokodemo-door", None, 4010),
    ],
)
def test_unusable_listeners_not_offered_or_reserved(lab, network, protocol, listen, port):
    ib = lab.cfg["inbounds"][0]
    ib.update(port=port, protocol=protocol, streamSettings={"network": network})
    if listen:
        ib["listen"] = listen
    assert "ru1" not in [item.tag for item in lab.svc.status().inbounds]
    with pytest.raises(HTTPException, match="TCP"):
        lab.svc.apply(lab.cmd(), "op")
    assert not lab.journal and not lab.restarts


@pytest.mark.parametrize("role", ["direct", "exit"])
def test_managed_xray_can_forward_independently_of_node_role(lab, role):
    with lab.factory.begin() as s:
        s.get(Node, 1).role = role
        if role == "exit":
            s.add(CascadeRoute(entry_node_id=3, exit_node_id=1, entry_inbound_tag="de", cascade_inbound_tag="ru3"))
    view = lab.svc.apply(lab.cmd(mode="xray"), "op").routes[0]
    assert view.status == "active"
    config = cascade_config(lab.cfg, **lab.restarts[-1][1])
    assert config["routing"]["rules"][-1]["inboundTag"] == ["ru1"]
    if role == "exit":
        assert config["inbounds"][2]["settings"]["clients"][0]["id"] == "uuid"


def test_cache_failure_is_retried_without_reapplying_listener(lab, monkeypatch):
    from app.services import managed_host_routes
    from app.utils.store import DictStorage

    seen = []

    def build(cache):
        seen.append(1)
        cache["prefix"] = 1
        if len(seen) == 1:
            raise OSError("failed read")
        cache["complete"] = 1

    cache = DictStorage(build)
    monkeypatch.setattr(service.xray, "hosts", cache, raising=False)
    monkeypatch.setattr(managed_host_routes, "sync_route_hosts", lambda db, row: True)
    command = lab.cmd()
    pending = lab.svc.apply(command, "op").routes[0]
    assert pending.status == "pending" and pending.revision == 1 and not cache
    done = lab.svc.apply(command, "op").routes[0]
    assert done.status == "active" and done.revision == 1 and len(lab.journal) == 1
    assert cache["complete"] and len(seen) == 2


def test_node_local_tag_filter_takes_precedence(lab, monkeypatch):
    node = lab.peers[1]
    rpc = node.pilot_request
    monkeypatch.setattr(
        node,
        "pilot_request",
        lambda session, path, **kw: (
            {"capabilities": {"managed_routes": 2}, "effective_inbound_tags": ["ru2"]}
            if path == "/"
            else rpc(session, path, **kw)
        ),
    )
    assert [ib.tag for ib in lab.svc.status().inbounds] == ["ru2"]
    with pytest.raises(HTTPException, match="локальной"):
        lab.svc.apply(lab.cmd(), "op")
    assert not lab.restarts and not lab.journal


def test_haproxy_respects_bs_accounting_on_both_nodes(lab):
    from app.models.node import NodeModify
    from app.services.route_node_changes import RouteNodeConflict, check_node_edit

    with lab.factory.begin() as s:
        s.get(Node, 2).is_bs = True
    assert not next(exit for exit in lab.svc.status().exits if exit.id == 2).haproxy_compatible
    with pytest.raises(HTTPException, match="БС-трафика"):
        lab.svc.apply(lab.cmd(), "op")
    with lab.factory.begin() as s:
        s.get(Node, 1).is_bs = True
    lab.svc.apply(lab.cmd(), "op")
    with lab.factory.begin() as s:
        for node_id in (1, 2):
            with pytest.raises(RouteNodeConflict):
                check_node_edit(s, s.get(Node, node_id), NodeModify(is_bs=False))


def reconnect_config(lab):
    # Both connect_node and restart_node use this pipeline after loading the row.
    import json

    from app.xray.node_config import build_node_config_json

    class WireConfig(Config):
        def to_json(self):
            return json.dumps(self)

    with lab.factory() as db:
        node = db.get(Node, 1)
        kwargs = _cascade_kwargs(db, node)
        return json.loads(build_node_config_json(WireConfig(lab.cfg), [ib.tag for ib in node.inbounds], kwargs, set()))


@pytest.mark.parametrize("damage", ["uuid", "private_key", "inbound", "derived_key"])
def test_restart_omits_only_broken_managed_cascade(lab, monkeypatch, damage):
    assert lab.svc.apply(lab.cmd(mode="xray"), "op").routes[0].status == "active"
    if damage == "uuid":
        with lab.factory.begin() as s:
            s.get(Node, 2).cascade_params = None
    elif damage == "private_key":
        del lab.cfg.inbounds_by_tag["nl"]["streamSettings"]["realitySettings"]["privateKey"]
    elif damage == "inbound":
        lab.cfg["inbounds"] = [ib for ib in lab.cfg["inbounds"] if ib["tag"] != "nl"]
    else:
        monkeypatch.setattr(service.xray.core, "get_x25519", lambda **_: None)
    output = reconnect_config(lab)
    assert [ib["tag"] for ib in output["inbounds"]] == ["ru2", "ru3"]


def test_reconnect_prioritizes_managed_rule_after_managed_denies_only(lab):
    api = dict(type="field", inboundTag=["API_INBOUND"], outboundTag="API")
    direct = dict(type="field", domain=["domain:example.org"], outboundTag="DIRECT")
    block = dict(type="field", domain=["domain:blocked.org"], outboundTag="custom-deny")
    other_block = dict(type="field", inboundTag=["ru3"], ip=["geoip:private"], outboundTag="custom-deny")
    base_rules = [api, direct, block, other_block]
    lab.cfg["outbounds"] = [dict(tag="DIRECT", protocol="freedom"), dict(tag="custom-deny", protocol="blackhole")]
    lab.cfg["routing"] = {"rules": base_rules}
    assert lab.svc.apply(lab.cmd(mode="xray"), "op").routes[0].status == "active"
    out = reconnect_config(lab)
    rules = out["routing"]["rules"]
    assert rules[:2] == [
        dict(block, inboundTag=["ru1"]),
        dict(type="field", inboundTag=["ru1"], outboundTag="CASCADE_OUT_2_nl"),
    ]
    assert rules[2:] == base_rules
    assert lab.cfg["routing"]["rules"] == base_rules


@pytest.mark.parametrize("mode", ["haproxy", "xray"])
def test_disabled_closes_entry_after_reconnect_and_can_be_reenabled(lab, mode):
    lab.svc.apply(lab.cmd(mode=mode), "op")
    disabled = lab.svc.apply(lab.cmd(mode=mode, rev=1, enabled=False), "op").routes[0]
    assert disabled.status == "disabled" and lab.owners[4001] == "down"
    assert "ru1" not in [ib["tag"] for ib in reconnect_config(lab)["inbounds"]]
    active = lab.svc.apply(lab.cmd(mode=mode, rev=2), "op").routes[0]
    assert active.status == "active" and lab.owners[4001] == ("up" if mode == "haproxy" else "xray")


def test_failed_reenable_keeps_previously_disabled_port_closed(lab):
    lab.svc.apply(lab.cmd(), "op")
    lab.svc.apply(lab.cmd(rev=1, enabled=False), "op")
    lab.blocked[4001] = "reject"
    view = lab.svc.apply(lab.cmd(rev=2), "op").routes[0]
    assert not view.enabled and view.revision == 2 and view.pending_command is None and lab.owners[4001] == "down"
    assert "ru1" not in [ib["tag"] for ib in reconnect_config(lab)["inbounds"]]


@pytest.mark.parametrize("disable", [False, True])
def test_unreachable_old_cascade_exit_does_not_hold_ingress(lab, disable):
    lab.svc.apply(lab.cmd(mode="xray"), "op")
    with lab.factory.begin() as s:
        s.get(Node, 2).status = "error"
    req = lab.cmd(mode="xray", target=2 if disable else 3, rev=1, enabled=not disable)
    view = lab.svc.apply(req, "op").routes[0]
    assert view.pending_command is None and view.revision == 2 and view.enabled != disable
    assert lab.owners[4001] == ("down" if disable else "xray")
    with lab.factory() as s:
        assert s.get(Node, 2).config_apply_pending


def test_exit_apply_timeout_restores_entry_and_fences_old_exit_config(lab, monkeypatch):
    # Node can apply the restart before the response is lost, then go offline.
    real = lab.svc._restart

    def flaky(node_id, *args, **kwargs):
        real(node_id, *args, **kwargs)
        if node_id == 3:
            with lab.factory.begin() as db:
                db.get(Node, 3).status = "error"
            raise NodeAPIError(0, "lost exit restart reply")

    lab.svc.apply(lab.cmd(), "op")
    monkeypatch.setattr(lab.svc, "_restart", flaky)
    view = lab.svc.apply(lab.cmd(mode="xray", target=3, rev=1), "op").routes[0]
    assert view.enabled and view.mode == "haproxy" and view.pending_command is None and view.revision == 1
    assert lab.owners[4001] == "up"
    with lab.factory() as db:
        assert db.get(Node, 3).config_apply_pending


@pytest.mark.parametrize("route_mode", ["haproxy", "xray", "disabled"])
@pytest.mark.parametrize(
    "replacement",
    [
        {"tag": "alias", "listen": "::", "port": "3999-4001"},
        {"tag": "alias", "listen": "192.0.2.1", "port": "3200,4001,5000-5010"},
        {"tag": "ru1", "listen": "192.0.2.1", "port": 4001},
        {"tag": "ru1", "listen": "0.0.0.0", "port": 4010},
    ],
)
def test_core_put_rejects_moved_socket_and_reconnect_closes_alias(lab, monkeypatch, tmp_path, route_mode, replacement):
    import importlib.util
    from pathlib import Path
    from unittest.mock import Mock

    mode = "haproxy" if route_mode == "disabled" else route_mode
    with lab.factory.begin() as s:
        s.get(Node, 1).inbounds = []
    lab.svc.apply(lab.cmd(mode=mode), "op")
    if route_mode == "disabled":
        lab.svc.apply(lab.cmd(mode=mode, rev=1, enabled=False), "op")
    candidate = lab.cfg.copy()
    candidate["inbounds"][0].update(replacement)
    # Exercise the actual PUT handler, verify rejection precedes every mutation.
    lab.cfg.api_port = 62100
    monkeypatch.setattr(service.xray, "XRayConfig", lambda payload, **kw: payload, raising=False)
    spec = importlib.util.spec_from_file_location(
        "core_config_guard", Path(__file__).parents[1] / "app/routers/core.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    path = tmp_path / "xray.json"
    path.write_text("unchanged")
    monkeypatch.setattr(module, "XRAY_JSON", path)
    restart = Mock()
    monkeypatch.setattr(service.xray.core, "restart", restart, raising=False)
    with lab.factory() as s, pytest.raises(HTTPException) as error:
        module.modify_core_config(candidate, admin=None, db=s)
    assert error.value.status_code == 409
    assert path.read_text() == "unchanged" and service.xray.config is lab.cfg
    restart.assert_not_called()
    # Direct filesystem edits, in-flight wave snapshots and old saved configs
    # still pass through the physical reservation at ordinary start/restart.
    lab.cfg["inbounds"] = candidate["inbounds"]
    live = {ib["tag"] for ib in reconnect_config(lab)["inbounds"]}
    assert "ru1" not in live and replacement["tag"] not in live
    assert {"ru2", "ru3"}.issubset(live)


def test_physically_disjoint_or_filtered_inbound_is_allowed(lab):
    from app.services.route_catalog import validate_managed_bindings

    lab.cfg["inbounds"][0]["listen"] = "192.0.2.1"
    lab.svc.apply(lab.cmd(), "op")
    candidate = lab.cfg.copy()
    candidate["inbounds"].append({"tag": "adjacent", "listen": "192.0.2.9", "port": "4000-4008", "protocol": "vless"})
    candidate["inbounds"].append({"tag": "filtered", "listen": "0.0.0.0", "port": 4001, "protocol": "vless"})
    with lab.factory() as s:
        validate_managed_bindings(s, candidate)
    candidate["inbounds"].pop()
    with lab.factory.begin() as s:
        s.get(Node, 1).inbounds = []
        s.flush()
        validate_managed_bindings(s, candidate)


@pytest.mark.parametrize("method", ["GET", "PUT"])
@pytest.mark.parametrize("is_sudo", [False, True])
def test_bot_scoped_managed_settings_require_sudo(monkeypatch, method, is_sudo):
    import importlib.util
    from pathlib import Path
    from unittest.mock import Mock

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.models.admin import Admin, oauth2_scheme

    spec = importlib.util.spec_from_file_location(
        "managed_auth_routes", Path(__file__).parents[1] / "app/routers/managed.py"
    )
    managed = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(managed)
    app = FastAPI()
    app.include_router(managed.router)
    db = object()
    app.dependency_overrides[managed.get_db] = lambda: db
    app.dependency_overrides[oauth2_scheme] = lambda: "token"
    monkeypatch.setattr(Admin, "get_admin", lambda token, db: Admin(username="operator", is_sudo=is_sudo))
    state = {"key": "bot_settings:42", "version": "v1", "source": "telegram"}
    read = Mock(return_value=state)
    push = Mock(return_value=state)
    update_hosts = Mock()
    monkeypatch.setattr(managed.svc, "read_managed_bot_state", read)
    monkeypatch.setattr(managed.svc, "apply_managed_bot_push", push)
    monkeypatch.setattr(managed.xray, "hosts", SimpleNamespace(update=update_hosts), raising=False)
    payload = {
        "data": {"username": "external_bot", "external_bot": True},
        "version": "v1",
        "source": "telegram",
        "access_token": "new-credential",
        "rotation_id": "rotation-1",
    }

    with TestClient(app) as client:
        response = client.request(
            method, "/api/managed/bot_settings/bots/42", **({"json": payload} if method == "PUT" else {})
        )

    if not is_sudo:
        assert response.status_code == 403
        read.assert_not_called()
        push.assert_not_called()
        update_hosts.assert_not_called()
    else:
        assert response.status_code == 200
        assert response.json() == {**state, "applied_at": None}
        if method == "GET":
            read.assert_called_once_with(db, "bot_settings", 42)
            push.assert_not_called()
            update_hosts.assert_not_called()
        else:
            push.assert_called_once_with(db, "bot_settings", 42, **payload)
            read.assert_not_called()
            update_hosts.assert_called_once_with()


@pytest.mark.parametrize("is_sudo", [False, True])
def test_revoke_external_bot_requires_sudo_and_confirms_source_id(monkeypatch, is_sudo):
    import importlib.util
    from pathlib import Path
    from unittest.mock import Mock

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.models.admin import Admin, oauth2_scheme

    spec = importlib.util.spec_from_file_location(
        "managed_revoke_auth", Path(__file__).parents[1] / "app/routers/managed.py"
    )
    managed = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(managed)
    app = FastAPI()
    app.include_router(managed.router)
    db = object()
    app.dependency_overrides[managed.get_db] = lambda: db
    app.dependency_overrides[oauth2_scheme] = lambda: "token"
    monkeypatch.setattr(Admin, "get_admin", lambda token, db: Admin(username="operator", is_sudo=is_sudo))
    revoke = Mock(return_value=True)
    monkeypatch.setattr(managed.svc, "revoke_external_bot", revoke)
    with TestClient(app) as client:
        response = client.post("/api/managed/bot-settings/bots/42/revoke")
    if is_sudo:
        assert response.status_code == 200 and response.json() == {"source_bot_id": 42, "revoked": True}
        revoke.assert_called_once_with(db, 42)
    else:
        assert response.status_code == 403
        revoke.assert_not_called()


def test_personal_ledger_binds_only_confirmed_exit(lab):
    import json

    from app.db.models import ProxyHost, User
    from app.services.torrent_projection import project, provision
    from app.xray.config import XRayConfig
    from app.xray.node_config import build_node_config_json

    lab.svc.apply(lab.cmd("ru1", "xray"), "op")
    with lab.factory.begin() as s:
        route = s.scalar(select(ManagedRoute))
        s.add(ProxyHost(id=1, remark="nl", address="test", inbound_tag="ru1", managed_route_id=route.id))
        s.add(User(id=1, username="alpha"))
        s.flush()
        provision(s)
        s.flush()
        kwargs = {}
        project(s, 2, kwargs)
        (account,) = kwargs["cascade_clients"]
        assert account["email"].startswith("cascade-")

        s.info["_panel_settings"] = {"torrent_enabled": True}
        base = XRayConfig(
            {
                "inbounds": [{"tag": "ru1", "port": 4001, "protocol": "vless"}],
                "outbounds": [{"tag": "DIRECT", "protocol": "freedom"}],
            }
        )
        cold = json.loads(build_node_config_json(base, ["ru1"], _cascade_kwargs(s, s.get(Node, 1)), []))
        (rule,) = [rule for rule in cold["routing"]["rules"] if rule.get("inboundTag") == ["ru1"]]
        assert rule["outboundTag"] == "CASCADE_DENY"
        assert {o["tag"] for o in cold["outbounds"]} == {"DIRECT", "CASCADE_DENY"}

        entry = {}
        project(s, 1, entry, {2: kwargs["torrent_revision"]})
        assert entry["personal"]["ru1"]["1.alpha"] == account["uuid"]


def test_new_subscriber_does_not_discard_earlier_event(lab):
    from app.db.models import ProxyHost, User
    from app.services.torrent_projection import project, provision

    lab.svc.apply(lab.cmd("ru1", "xray"), "op")
    with lab.factory.begin() as s:
        route = s.scalar(select(ManagedRoute))
        s.add(ProxyHost(id=1, remark="nl", address="test", inbound_tag="ru1", managed_route_id=route.id))
        s.add(User(id=1, username="first"))
        s.flush()
        provision(s)
        s.flush()
        before = project(s, 2, {})
        s.add(User(id=2, username="second"))
        s.flush()
        provision(s)
        s.flush()
        assert project(s, 2, {}) == before


def test_poll_orders_exit_before_entry(lab, monkeypatch):
    from app.db.models import ProxyHost, User
    from app.jobs import torrent_events as job

    lab.svc.apply(lab.cmd("ru1", "xray"), "op")
    with lab.factory.begin() as s:
        route = s.scalar(select(ManagedRoute))
        s.add(ProxyHost(id=1, remark="nl", address="test", inbound_tag="ru1", managed_route_id=route.id))
        s.add(User(id=1, username="first"))
    monkeypatch.setattr(job, "GetDB", lab.factory)
    monkeypatch.setattr(job, "get_panel_settings", lambda db: dict(torrent_enabled=True, torrent_minutes=60))
    loaded = {}
    calls = []

    def restart(node_id, **kw):
        with lab.factory() as db:
            from app.services.torrent_projection import project

            opts = {}
            project(db, node_id, opts, loaded)
            loaded[node_id] = opts["torrent_revision"]
            calls.append(node_id)

    monkeypatch.setattr(job, "restart_node", restart, raising=False)
    for i, peer in lab.peers.items():
        monkeypatch.setattr(
            peer,
            "pilot_request",
            lambda session, path, n=i, **kw: {
                "capabilities": {"torrent_events": 1, "torrent_hot": 1},
                "events": [],
                "revision": loaded.get(n),
            },
        )
    # Опрос только ставит синхронизацию в очередь. Исполняем именно запланированную задачу.
    pending = []

    def schedule(fn, *, args, **options):
        assert fn is job.synchronize
        pending.append((fn, args))

    monkeypatch.setattr(job, "scheduler", SimpleNamespace(add_job=schedule))
    hot = []

    def tick():
        before = (calls.copy(), hot.copy())
        job.poll()
        assert (calls, hot) == before
        assert len(pending) == 1
        fn, args = pending.pop()
        fn(*args)

    tick()
    assert calls == [2]
    tick()
    tick()
    assert calls == [2, 1]
    with lab.factory.begin() as s:
        s.add(User(id=2, username="second"))

    def sync(sessions, node_id, peer, session, expected, revision):
        assert loaded[node_id] == expected
        hot.append(node_id)
        loaded[node_id] = revision

    monkeypatch.setattr(job, "sync", sync, raising=False)
    tick()
    tick()
    tick()
    assert calls == [2, 1]
    assert hot == [2, 1]


def test_exit_only_detection_maps_to_one_entry_and_user(lab):
    from datetime import UTC, datetime

    from app.db.models import ProxyHost, TorrentRestriction, User
    from app.services.torrent_events import ingest
    from app.services.torrent_projection import blocked_pairs, project, provision, rollout_status

    lab.svc.apply(lab.cmd("ru1", "xray"), "op")
    with lab.factory.begin() as s:
        route = s.scalar(select(ManagedRoute))
        s.add(ProxyHost(id=1, remark="nl", address="test", inbound_tag="ru1", managed_route_id=route.id))
        s.add_all([User(id=1, username="first"), User(id=2, username="second")])
        s.flush()
        provision(s)
        s.flush()
        opts = {}
        generation = project(s, 2, opts)
        account = opts["cascade_clients"][1]
        now = datetime.now(UTC)
        event = dict(
            generation=generation,
            inbound_tag=account["inbound_tag"],
            email=account["email"],
            outbound_tag="TORRENT",
            observed_at=now.timestamp(),
            event_id="bded4751-e117-4188-bb47-6328a928fb5a",
        )
        assert ingest(s, 2, event, now.replace(tzinfo=None), 60) == "pending"
        s.flush()
        assert blocked_pairs(s, 2) == {(1, "ru1")}
        assert not blocked_pairs(s, 1)
        assert s.query(TorrentRestriction).count() == 1
        assert {item["node"] for item in rollout_status(s)} == {1, 2}
