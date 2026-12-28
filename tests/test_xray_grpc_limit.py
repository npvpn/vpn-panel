"""Регрессия NPVPN-2554. Проверяем транспорт на настоящем gRPC, без базы и ядра Xray."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import grpc
import pytest
from prometheus_client import REGISTRY

from xray_api import XRay, exceptions
from xray_api.proto.app.stats.command import command_pb2 as pb
from xray_api.proto.app.stats.command import command_pb2_grpc as rpc


@pytest.fixture
def endpoint():
    calls = []

    class Service(rpc.StatsServiceServicer):
        def QueryStats(self, request, context):
            calls.append((request.pattern, request.reset))
            response = pb.QueryStatsResponse()
            for i in range(60000):
                response.stat.add(name=f"{request.pattern}{i:050d}>>>traffic>>>uplink", value=1)
            assert 4 * 1024**2 < response.ByteSize() < 5 * 1024**2
            return response

    with ThreadPoolExecutor(max_workers=1) as pool:
        server = grpc.server(pool)
        rpc.add_StatsServiceServicer_to_server(Service(), server)
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        try:
            yield port, calls
        finally:
            server.stop(0).wait()


def test_large_outbound_reset_is_delivered_once(endpoint):
    """Панель принимает более 4 МиБ до фильтрации и учитывает каждое значение."""
    port, calls = endpoint
    client = XRay("127.0.0.1", port)
    with client._channel:
        assert sum(s.value for s in client.get_outbounds_stats(reset=True, timeout=5)) == 60000
    assert calls == [("outbound>>>", True)]


@pytest.mark.parametrize("target", [None, "Gozargah"])
def test_tls_preserves_verification_and_limit(target):
    """Лимит действует и при отсутствии переопределения TLS-имени."""
    with patch("grpc.secure_channel") as channel:
        XRay("localhost", 443, ssl_cert=b"test", ssl_target_name=target)
    options = dict(channel.call_args.kwargs["options"])
    assert options["grpc.max_receive_message_length"] == 32 * 1024**2
    assert options.get("grpc.ssl_target_name_override") == target


def test_rejected_reset_is_counted_without_retry(endpoint, monkeypatch, caplog):
    """После отказа счётчики уже могут быть сброшены."""
    from xray_api import base

    port, calls = endpoint
    monkeypatch.setattr(base, "XRAY_GRPC_MAX_RECEIVE_MB", 4)
    client = XRay("127.0.0.1", port)
    labels = {"node_id": "other", "kind": "user"}
    metric = "xray_query_stats_oversize_total"
    before = REGISTRY.get_sample_value(metric, labels) or 0
    with client._channel, pytest.raises(exceptions.XrayError):
        list(client.get_users_stats(reset=True, timeout=5))
    assert calls == [("user>>>", True)]
    assert REGISTRY.get_sample_value(metric, labels) == before + 1
    assert "reset=True" in caplog.text and "4194304" in caplog.text


def test_near_limit_warns_once_and_measures_size(endpoint, monkeypatch, caplog):
    """Серия больших ответов не засоряет журнал и не теряет показания."""
    from xray_api import base
    from xray_api.telemetry import stats_node

    port, calls = endpoint
    monkeypatch.setattr(base, "XRAY_GRPC_MAX_RECEIVE_MB", 6)
    client = XRay("127.0.0.1", port)
    token = stats_node.set("8")
    try:
        with client._channel:
            for _ in range(2):
                assert sum(x.value for x in client.get_outbounds_stats(timeout=5)) == 60000
    finally:
        stats_node.reset(token)
    labels = {"node_id": "8", "kind": "outbound"}
    assert REGISTRY.get_sample_value("xray_query_stats_response_bytes", labels) > 4 * 1024**2
    assert REGISTRY.get_sample_value("xray_query_stats_duration_seconds_count", labels) >= 2
    assert caplog.text.count("near receive limit") == 1


def test_xray_import_during_prometheus_describe():
    """При запуске панели коллектор БД импортирует Xray под блокировкой реестра."""
    import subprocess
    import sys

    subprocess.run(
        [
            sys.executable,
            "-c",
            """
from prometheus_client import REGISTRY
class Collector:
    def describe(self):
        import xray_api
        return []
REGISTRY.register(Collector())
""",
        ],
        timeout=4,
        check=True,
    )


def test_configured_limit_is_used_by_local_channel(monkeypatch):
    """Проверяем чтение настройки в отдельном процессе до инициализации клиента."""
    import subprocess
    import sys

    monkeypatch.setenv("XRAY_GRPC_MAX_RECEIVE_MB", "16")
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
from unittest.mock import patch
from xray_api import XRay
with patch("grpc.insecure_channel") as channel:
    XRay("127.0.0.1", 1234)
    assert dict(channel.call_args.kwargs["options"])["grpc.max_receive_message_length"] == 16 * 1024**2
""",
        ],
        check=True,
    )


def test_telemetry_error_does_not_discard_reset_response(endpoint, caplog):
    """Поломка экспортёра не лишает панель полученной дельты."""
    from xray_api import telemetry

    port, calls = endpoint
    client = XRay("127.0.0.1", port)
    with patch.object(telemetry.size, "labels", side_effect=RuntimeError("broken exporter")), client._channel:
        assert sum(x.value for x in client.get_users_stats(reset=True, timeout=5)) == 60000
    assert calls == [("user>>>", True)]
    assert "Could not record QueryStats metrics" in caplog.text
