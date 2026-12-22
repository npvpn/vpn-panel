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
