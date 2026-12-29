"""Откат правил, клиентов и outbound при сбое горячего обновления Xray."""

from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace

import grpc
import pytest

from app.xray import torrent_hot
from xray_api import exceptions
from xray_api.proto.app.proxyman.command import command_pb2_grpc as handler_proto
from xray_api.proto.app.router.command import command_pb2_grpc as router_proto
from xray_api.proto.common.serial.typed_message_pb2 import TypedMessage
from xray_api.proto.core.config_pb2 import OutboundHandlerConfig


class RejectedUpdate(grpc.RpcError):
    def details(self):
        return "routing update rejected"


class DuplicateOutbound(grpc.RpcError):
    def __init__(self, tag):
        self.tag = tag

    def details(self):
        return "existing tag found: " + self.tag


@pytest.fixture
def cascade(monkeypatch):
    direct = {"type": "field", "inboundTag": ["api"], "outboundTag": "API"}
    deny = {"type": "field", "inboundTag": ["client-a"], "outboundTag": "CASCADE_DENY"}
    routing = {"rules": [direct, deny]}
    state = {"instance": "instance", "routing": routing, "outbounds": [], "clients": [], "flows": {"exit-a": ""}}
    options = {
        "entry_routes": [
            {
                "entry_inbound_tag": "client-a",
                "exit_node_id": 2,
                "cascade_inbound_tag": "exit-b",
                "address": "vpn.example",
                "port": 443,
                "sni": "vpn.example",
                "public_key": "test-key",
                "short_id": "",
            }
        ],
        "personal": {"client-a": {"1.first": "11111111-1111-4111-8111-111111111111"}},
        "cascade_clients": [
            {"inbound_tag": "exit-a", "email": "cascade-first", "uuid": "22222222-2222-4222-8222-222222222222"}
        ],
        "strategy": "random",
    }

    def compile_config(_, config):
        outbounds = [OutboundHandlerConfig(tag=o["tag"]) for o in config.get("outbounds", [])]
        return outbounds, TypedMessage(type="previous" if config["routing"] == routing else "updated")

    class Core:
        _channel = None

        def __init__(self):
            self.outbounds = {"direct"}
            self.clients = {("exit-a", "ordinary-user")}
            self.routing = "previous"

        def add_inbound_user(self, *, tag, user, timeout):
            if (tag, user.email) in self.clients:
                raise exceptions.EmailExistsError("User already exists", user.email)
            self.clients.add((tag, user.email))

        def remove_inbound_user(self, *, tag, email, timeout):
            self.clients.remove((tag, email))

        def AddOutbound(self, request, *, timeout):
            if request.outbound.tag in self.outbounds:
                raise DuplicateOutbound(request.outbound.tag)
            self.outbounds.add(request.outbound.tag)

        def RemoveOutbound(self, request, *, timeout):
            self.outbounds.remove(request.tag)

        def AddRule(self, request, *, timeout):
            assert not request.shouldAppend
            self.routing = request.config.type
            if self.routing == "updated":
                raise RejectedUpdate()

    core = Core()
    monkeypatch.setattr(torrent_hot, "compile_config", compile_config)
    monkeypatch.setattr(handler_proto, "HandlerServiceStub", lambda _: core)
    monkeypatch.setattr(router_proto, "RoutingServiceStub", lambda _: core)
    return core, state, options


def test_rejected_hot_update_removes_resources_from_failed_attempt(cascade):
    core, state, options = cascade
    with pytest.raises(RejectedUpdate):
        torrent_hot.apply_delta(core, "xray", state, options)

    assert core.routing == "previous"
    assert core.outbounds == {"direct"}
    assert core.clients == {("exit-a", "ordinary-user")}


def test_failed_rule_rollback_preserves_resources_for_active_rules(cascade, monkeypatch):
    """После потери ответа AddRule ресурсы нужны до подтверждённого отката."""
    core, state, options = cascade
    config, _ = torrent_hot.plan(state, options)
    outbound = config["outbounds"][0]["tag"]

    def fail_rollback(request, *, timeout):
        if request.config.type == "previous":
            raise TimeoutError("rollback not applied")
        core.routing = request.config.type
        raise TimeoutError("update reply lost")

    monkeypatch.setattr(core, "AddRule", fail_rollback)

    with pytest.raises(TimeoutError, match="update reply lost"):
        torrent_hot.apply_delta(core, "xray", state, options)

    assert core.routing == "updated"
    assert core.outbounds == {"direct", outbound}
    assert core.clients == {("exit-a", "ordinary-user"), ("exit-a", "cascade-first")}


@pytest.mark.parametrize("restore_rules", [True, False])
def test_sync_marks_unconfirmed_routing_on_node(cascade, monkeypatch, restore_rules):
    """Опрос увидит незавершённое обновление, даже если желаемая ревизия вернётся к прежней."""
    from app import xray
    from app.xray import operations

    core, snapshot, options = cascade
    previous = "gen.previous.entry"
    target = "gen.updated.entry"
    reported = previous
    options["torrent_revision"] = target
    add_rule = core.AddRule

    def request(session, path, *, expected, revision=None, state=None):
        nonlocal reported
        assert session == "session"
        assert path == "/torrent-sync"
        assert expected == reported
        if revision is None:
            return snapshot
        assert state == snapshot
        reported = revision
        return {"revision": reported}

    def replace_rules(request, *, timeout):
        assert torrent_hot.needs_reconcile(reported)
        if not restore_rules and request.config.type == "previous":
            raise TimeoutError("rollback not applied")
        add_rule(request, timeout=timeout)

    node = SimpleNamespace(_session_id="session", api=core, pilot_request=request, torrent_revision=previous)
    monkeypatch.setattr(xray, "nodes", {1: node}, raising=False)
    monkeypatch.setattr(xray, "core", SimpleNamespace(executable_path="xray"), raising=False)
    monkeypatch.setattr(operations, "_node_operation_lock", lambda _: nullcontext())
    monkeypatch.setattr(operations, "_cascade_kwargs", lambda *_: options)
    monkeypatch.setattr(core, "AddRule", replace_rules)

    def sessions():
        return nullcontext(SimpleNamespace(get=lambda *_: None))

    with pytest.raises(RejectedUpdate):
        torrent_hot.sync(sessions, 1, node, "session", previous, target)

    if restore_rules:
        assert reported == previous
    else:
        assert reported == "gen.reconcile"
        assert node.torrent_revision is None


def test_rollback_preserves_resources_that_existed_before_the_attempt(cascade):
    core, state, options = cascade
    config, _ = torrent_hot.plan(state, options)
    outbound = config["outbounds"][0]["tag"]
    core.outbounds.add(outbound)
    core.clients.add(("exit-a", "cascade-first"))

    with pytest.raises(RejectedUpdate):
        torrent_hot.apply_delta(core, "xray", state, options)

    assert core.routing == "previous"
    assert core.outbounds == {"direct", outbound}
    assert core.clients == {("exit-a", "ordinary-user"), ("exit-a", "cascade-first")}


def test_staging_exit_clients_preserves_existing_entry_routing(cascade):
    core, state, options = cascade
    active = torrent_hot.PREFIX + "already-active"
    state["outbounds"] = [active]
    state["routing"]["rules"].insert(1, {"type": "field", "inboundTag": ["client-a"], "outboundTag": active})
    core.outbounds.add(active)
    options["personal"] = {"client-a": {}}

    updated = torrent_hot.apply_delta(core, "xray", state, options, exit_only=True)

    assert updated["routing"] == state["routing"]
    assert updated["outbounds"] == [active]
    assert core.routing == "previous"
    assert core.outbounds == {"direct", active}
    assert core.clients == {("exit-a", "ordinary-user"), ("exit-a", "cascade-first")}


@pytest.mark.parametrize("operation", ["add_inbound_user", "AddOutbound"])
def test_uncertain_add_does_not_remove_live_resource(cascade, monkeypatch, operation):
    """После потери подтверждения снимка таймаут повтора не доказывает создание ресурса."""
    core, state, options = cascade
    config, _ = torrent_hot.plan(state, options)
    outbound = config["outbounds"][0]["tag"]
    core.outbounds.add(outbound)
    core.clients.add(("exit-a", "cascade-first"))

    def timeout(*args, **kwargs):
        raise TimeoutError

    monkeypatch.setattr(core, operation, timeout)
    with pytest.raises(TimeoutError):
        torrent_hot.apply_delta(core, "xray", state, options)
    assert ("exit-a", "cascade-first") in core.clients
    assert outbound in core.outbounds


def test_exit_rapid_renewal_after_lost_snapshot(cascade, monkeypatch):
    from app import xray
    from app.services.torrent_scope import next_apply
    from app.xray import operations

    core, snapshot, options = cascade
    client = ("exit-a", "cascade-first")
    core.clients.add(client)
    snapshot["clients"] = [list(client)]
    previous, expired = "gen.active.pending", "gen.expired.pending"
    reported = previous
    accounts = options.pop("cascade_clients")
    options["torrent_revision"] = expired

    def request(session, path, *, expected, revision=None, state=None):
        nonlocal reported
        assert expected == reported
        if revision is None:
            return snapshot
        if revision == expired:
            raise TimeoutError("snapshot not delivered")
        assert client in core.clients
        reported = revision
        return {"revision": revision}

    node = SimpleNamespace(_session_id="session", api=core, pilot_request=request, torrent_revision=previous)
    monkeypatch.setattr(xray, "nodes", {1: node}, raising=False)
    monkeypatch.setattr(xray, "core", SimpleNamespace(executable_path="xray"), raising=False)
    monkeypatch.setattr(operations, "_cascade_kwargs", lambda *_: options)

    def sessions():
        return nullcontext(SimpleNamespace(get=lambda *_: None))

    with pytest.raises(TimeoutError, match="snapshot not delivered"):
        torrent_hot.sync(sessions, 1, node, "session", previous, expired)
    assert client not in core.clients
    options.update(torrent_revision=previous, cascade_clients=accounts)
    assert next_apply({1: previous}, {1: reported}, {}) == [1]
    assert torrent_hot.needs_reconcile(reported)
    assert node.torrent_revision is None


def test_snapshot_wire_reuses_token_and_sends_only_changed_range():
    rules = [{"user": [str(i)]} for i in range(30000)]
    state = dict(instance="a", routing={"rules": rules}, clients=[], outbounds=[], flows={})
    calls = []

    def request(session, path, **params):
        calls.append(params)
        if "revision" in params:
            return dict(revision=params["revision"], sync_token="second")
        if params.get("known_token") == "second":
            return dict(unchanged=True, sync_token="second")
        return dict(state, sync_token="first")

    node = SimpleNamespace(pilot_request=request)
    wire = torrent_hot.SnapshotWire(node, "s", "old")
    updated = dict(state, routing={"rules": rules[:5] + rules[6:]})
    wire.commit("old", "new", updated)
    assert calls[-1]["patch"] == {"rules": [5, 6, []]}
    assert calls[-1]["known_token"] == "first" and "state" not in calls[-1]
    assert torrent_hot.SnapshotWire(node, "s", "new").state == updated
    assert calls[-1]["known_token"] == "second"
    assert torrent_hot.SnapshotWire(node, "different", "new").state == state
    assert "known_token" not in calls[-1]
