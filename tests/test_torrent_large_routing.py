"""Большие горячие обновления маршрутизации и восстановление после ошибки."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
from contextlib import ExitStack
from socketserver import BaseRequestHandler, TCPServer
from threading import Thread
from time import perf_counter
from types import SimpleNamespace

import grpc
import pytest

from app.xray import torrent_hot
from xray_api.proto.app.router.command import command_pb2_grpc as router_proto
from xray_api.proto.app.router.command.command_pb2 import RoutingContext
from xray_api.proto.app.router.command.command_pb2 import TestRouteRequest as RouteRequest
from xray_api.proto.app.router.command.command_pb2_grpc import RoutingServiceStub


@pytest.fixture
def xray(tmp_path):
    executable = shutil.which(os.getenv("XRAY_EXECUTABLE_PATH", "xray"))
    if not executable:
        pytest.skip("Требуется установленный Xray")
    with ExitStack() as reservations:
        ports = {}
        for tag in ("API_INBOUND", "entry", "ordinary"):
            sock = reservations.enter_context(socket.socket())
            sock.bind(("127.0.0.1", 0))
            ports[tag] = sock.getsockname()[1]

    class Echo(BaseRequestHandler):
        def handle(self):
            self.request.sendall(self.request.recv(1024))

    upstream = TCPServer(("127.0.0.1", 0), Echo)
    thread = Thread(target=upstream.serve_forever)
    thread.start()
    config = tmp_path / "core.json"
    config.write_text(
        json.dumps(
            {
                "api": {"tag": "API", "services": ["RoutingService"]},
                "inbounds": [
                    {
                        "tag": tag,
                        "protocol": "dokodemo-door",
                        "listen": "127.0.0.1",
                        "port": port,
                        "settings": {"address": "127.0.0.1", "port": upstream.server_address[1]},
                    }
                    for tag, port in ports.items()
                ],
                "outbounds": [
                    {"tag": tag, "protocol": protocol}
                    for tag, protocol in (
                        ("direct", "freedom"),
                        ("CASCADE_DENY", "blackhole"),
                        (torrent_hot.PREFIX + "first", "freedom"),
                        (torrent_hot.PREFIX + "second", "freedom"),
                    )
                ],
                "routing": {"rules": [_rule("API_INBOUND", "API")]},
            }
        )
    )
    process = subprocess.Popen(
        [executable, "run", "-c", str(config)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    try:
        with grpc.insecure_channel(f"127.0.0.1:{ports['API_INBOUND']}") as channel:
            grpc.channel_ready_future(channel).result(timeout=5)
            yield executable, RoutingServiceStub(channel), process, ports, channel
    finally:
        process.terminate()
        process.wait(timeout=5)
        upstream.shutdown()
        upstream.server_close()
        thread.join(timeout=5)


def _rule(inbound, outbound, **conditions):
    return {"type": "field", "inboundTag": [inbound], "outboundTag": outbound, **conditions}


def _outbound(router, inbound, user="", domain=""):
    request = RouteRequest(RoutingContext=RoutingContext(InboundTag=inbound, User=user, TargetDomain=domain))
    return router.TestRoute(request, timeout=5).OutboundTag


def _echo(port):
    with socket.create_connection(("127.0.0.1", port), timeout=1) as sock:
        try:
            sock.sendall(b"probe")
            return sock.recv(5) == b"probe"
        except ConnectionResetError:
            return False


def _large_config(amount):
    balancer = torrent_hot.BALANCER + "last"
    return {
        "rules": [
            _rule("API_INBOUND", "API"),
            _rule("entry", "CASCADE_DENY", domain=["full:deny.invalid"]),
            *(_rule("entry", torrent_hot.PREFIX + "first", user=[f"{i:05}.{i:090}"]) for i in range(amount - 1)),
            {"type": "field", "inboundTag": ["entry"], "user": ["last"], "balancerTag": balancer},
            _rule("entry", "CASCADE_DENY"),
            _rule("ordinary", "CASCADE_DENY", domain=["full:deny.invalid"]),
            {"type": "field", "network": "tcp,udp", "outboundTag": "direct"},
        ],
        "balancers": [{"tag": balancer, "selector": [torrent_hot.PREFIX + "second"], "strategy": {"type": "random"}}],
    }


def test_large_router_update_keeps_default_deny_and_api(xray):
    """Штатный Xray применяет более 4 МиБ правил с сохранением API и приоритета запрета."""
    executable, router, process, ports, _ = xray
    routing = _large_config(50_000)
    _, compiled = torrent_hot.compile_config(executable, {"routing": routing})
    assert compiled.ByteSize() > 4 * 1024 * 1024
    started = perf_counter()
    update = torrent_hot.prepare_routing_update(executable, routing, compiled)
    prepared = perf_counter()
    assert len(update.requests) > 1
    assert all(request.ByteSize() <= 4 * 1024 * 1024 for request in update.requests)

    class ObservedRouter:
        def AddRule(self, request, *, timeout):
            router.AddRule(request, timeout=timeout)
            assert _outbound(router, "API_INBOUND") == "API"
            assert _outbound(router, "entry", user="unknown") == "CASCADE_DENY"
            assert _outbound(router, "entry", user="last") == "CASCADE_DENY"
            assert _outbound(router, "entry", user="00000." + "0" * 90) == torrent_hot.PREFIX + "first"
            assert _outbound(router, "entry", user="00000." + "0" * 90, domain="deny.invalid") == "CASCADE_DENY"
            assert _echo(ports["ordinary"])
            assert not _echo(ports["entry"])

        def RemoveRule(self, request, *, timeout):
            router.RemoveRule(request, timeout=timeout)
            assert _outbound(router, "API_INBOUND") == "API"
            assert _outbound(router, "entry", user="unknown") == "CASCADE_DENY"
            assert _outbound(router, "ordinary", domain="deny.invalid") == "CASCADE_DENY"
            assert _echo(ports["ordinary"])
            assert not _echo(ports["entry"])

    update.apply(ObservedRouter())
    print(
        f"50k rules: {compiled.ByteSize()} bytes, prepare {prepared - started:.2f}s, "
        f"apply plus probes {perf_counter() - prepared:.2f}s, AddRule RPCs {len(update.requests)}"
    )
    assert process.poll() is None
    assert _outbound(router, "entry", user="last") == torrent_hot.PREFIX + "second"
    assert _outbound(router, "entry", user="00000." + "0" * 90) == torrent_hot.PREFIX + "first"


def test_large_router_update_restores_fragmented_previous_state(xray, monkeypatch):
    """Потеря ответа при добавлении фрагмента восстанавливает прежние правила объёмом более 4 МиБ."""
    executable, router, process, ports, channel = xray
    previous = _large_config(50_000)
    target = _large_config(50_000)
    target["rules"][-4]["user"] = ["new"]
    _, compiled = torrent_hot.compile_config(executable, {"routing": previous})
    torrent_hot.prepare_routing_update(executable, previous, compiled).apply(router)
    assert _outbound(router, "entry", user="last") == torrent_hot.PREFIX + "second"
    assert _outbound(router, "entry", user="new") == "CASCADE_DENY"

    class LostAcknowledgement:
        lost = False

        def AddRule(self, request, *, timeout):
            router.AddRule(request, timeout=timeout)
            assert not _echo(ports["entry"])
            if request.shouldAppend and not self.lost:
                self.lost = True
                raise TimeoutError("Lost acknowledgement")

        def RemoveRule(self, request, *, timeout):
            router.RemoveRule(request, timeout=timeout)

    peer = LostAcknowledgement()
    tags = [torrent_hot.PREFIX + name for name in ("first", "second")]
    state = {"routing": previous, "outbounds": tags, "clients": [], "flows": {}}
    # Keep both healthy outbounds in the target projection.
    config = {"outbounds": [{"tag": tag} for tag in tags], "routing": target}
    monkeypatch.setattr(torrent_hot, "plan", lambda *_args, **_kw: (config, {}))
    monkeypatch.setattr(router_proto, "RoutingServiceStub", lambda _channel: peer)
    checkpoints = []

    def before_replace():
        checkpoints.append("pending")
        return lambda: checkpoints.append("restored")

    with pytest.raises(TimeoutError, match="Lost acknowledgement"):
        torrent_hot.apply_delta(SimpleNamespace(_channel=channel), executable, state, {}, before_replace=before_replace)

    assert peer.lost
    assert checkpoints == ["pending", "restored"]
    assert process.poll() is None
    assert _outbound(router, "entry", user="last") == torrent_hot.PREFIX + "second"
    assert _outbound(router, "entry", user="new") == "CASCADE_DENY"
    assert _echo(ports["ordinary"])


@pytest.mark.parametrize("large_previous", [False, True])
def test_unsplittable_rule_stops_before_applying_target_or_rollback(xray, monkeypatch, large_previous):
    """Даже невозможность собрать откат должна останавливать обновление до записи в Xray."""
    executable, router, _, _, channel = xray
    monkeypatch.setattr(torrent_hot, "ROUTING_REQUEST_LIMIT", 1024)
    previous, target = _large_config(2), _large_config(2)
    oversized = previous if large_previous else target
    oversized["rules"][2]["user"] = ["x" * 2048]
    tags = [torrent_hot.PREFIX + name for name in ("first", "second")]
    state = {"routing": previous, "outbounds": tags, "clients": [], "flows": {}}
    config = {"outbounds": [{"tag": tag} for tag in tags], "routing": target}
    monkeypatch.setattr(torrent_hot, "plan", lambda *_args, **_kw: (config, {}))
    with pytest.raises(ValueError, match="Single routing item"):
        torrent_hot.apply_delta(
            SimpleNamespace(_channel=channel),
            executable,
            state,
            {},
            before_replace=lambda: pytest.fail("unexpected routing mutation"),
        )
    assert _outbound(router, "API_INBOUND") == "API"
