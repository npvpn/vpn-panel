"""Охват рестартов при сохранении Core settings Xray."""

from __future__ import annotations

import copy
import importlib.util
import os
import sys
from concurrent.futures import Future
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, mock_open

import pytest

# config.py parses DEBUG at import time; the surrounding IDE exports a non-boolean
# development label, while the production-like router test requires a bool value.
os.environ["DEBUG"] = "false"

# Загружает реальные ORM-модули и убирает лёгкие package-stub'ы из conftest.
from tests.test_host_balancing_db import db as _load_panel  # noqa: F401


class Config(dict):
    """Минимальный нормализованный конфиг без обращения к БД в include_db_users."""

    def __init__(self, payload: dict, *, api_port: int):
        super().__init__(copy.deepcopy(payload))
        self.api_port = api_port
        if not any(inbound["tag"] == "API_INBOUND" for inbound in self["inbounds"]):
            self["inbounds"].insert(0, {"tag": "API_INBOUND", "protocol": "dokodemo-door", "port": api_port})

    def include_db_users(self):
        return self

    @property
    def inbounds_by_tag(self) -> dict[str, dict]:
        return {
            inbound["tag"]: inbound
            for inbound in self["inbounds"]
            if inbound["protocol"] in {"vless", "vmess", "trojan", "shadowsocks"}
        }


def _payload(*inbounds: dict, **extra) -> dict:
    return {
        "log": {"logLevel": "warning"},
        "inbounds": list(inbounds),
        "outbounds": [{"tag": "direct"}],
        **extra,
    }


@pytest.fixture
def route(monkeypatch):
    runtime = SimpleNamespace()
    xray_module = ModuleType("app.xray")
    xray_module.__path__ = [str(Path(__file__).parents[1] / "app/xray")]
    xray_module.XRayConfig = Config
    monkeypatch.setitem(sys.modules, "app.xray", xray_module)
    monkeypatch.setattr(sys.modules["app"], "xray", runtime, raising=False)
    spec = importlib.util.spec_from_file_location(
        "core_config_apply_under_test", Path(__file__).parents[1] / "app/routers/core.py"
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def configured_route(route, monkeypatch):
    def restart_core_impl():
        return route.xray.config.include_db_users()

    restart_core = Mock(side_effect=restart_core_impl)
    restart_node = Mock()
    hosts_update = Mock()
    config = _payload(
        {"tag": "A", "protocol": "vless", "port": 443},
        {"tag": "B", "protocol": "vless", "port": 8443},
    )
    monkeypatch.setattr(route, "XRayConfig", Config)
    monkeypatch.setattr(route, "validate_managed_bindings", Mock())
    monkeypatch.setattr(route, "_cascade_dependent_node_ids", lambda db, tags: set())
    monkeypatch.setattr(route.xray, "config", Config(config, api_port=62051), raising=False)
    monkeypatch.setattr(route.xray, "core", SimpleNamespace(restart=restart_core), raising=False)
    monkeypatch.setattr(
        route.xray,
        "nodes",
        {
            1: SimpleNamespace(_session_id="one", inbound_tags={"A"}),
            2: SimpleNamespace(_session_id="two", inbound_tags={"B"}),
            3: SimpleNamespace(_session_id="three", inbound_tags=set()),
            4: SimpleNamespace(_session_id=None, inbound_tags={"A"}),
        },
        raising=False,
    )
    monkeypatch.setattr(route.xray, "operations", SimpleNamespace(restart_node=restart_node), raising=False)
    monkeypatch.setattr(route.xray, "hosts", SimpleNamespace(update=hosts_update), raising=False)
    return route, config, restart_core, restart_node, hosts_update


def _restart_ids(restart_node: Mock) -> list[int]:
    return [call.args[0] for call in restart_node.call_args_list]


def test_core_config_put_restarts_only_nodes_using_changed_inbound(configured_route, monkeypatch):
    """Изменённый inbound затрагивает его ноду и ноду без фильтра тегов."""
    route, config, _, restart_node, _ = configured_route
    candidate = copy.deepcopy(config)
    candidate["inbounds"][0]["port"] = 444
    open_mock = mock_open()
    monkeypatch.setattr("builtins.open", open_mock)

    route.modify_core_config(candidate, admin=None, db=Mock())

    assert _restart_ids(restart_node) == [1, 3]


def test_core_config_put_builds_user_config_once_inside_core_restart(configured_route, monkeypatch):
    """PUT не собирает снимок до входа в сериализированный restart core."""
    route, config, restart_core, restart_node, _ = configured_route
    candidate = copy.deepcopy(config)
    candidate["inbounds"][0]["port"] = 444
    calls = 0

    def include_db_users(self):
        nonlocal calls
        calls += 1
        return self

    monkeypatch.setattr(Config, "include_db_users", include_db_users)
    monkeypatch.setattr("builtins.open", mock_open())

    route.modify_core_config(candidate, admin=None, db=Mock())

    restart_core.assert_called_once_with()
    assert calls == 1
    assert _restart_ids(restart_node) == [1, 3]


def test_core_config_put_restarts_nodes_using_removed_inbound(configured_route, monkeypatch):
    """Удалённый inbound перезапускает ноды, где его нужно снять."""
    route, config, _, restart_node, _ = configured_route
    candidate = copy.deepcopy(config)
    candidate["inbounds"] = [candidate["inbounds"][1]]
    monkeypatch.setattr("builtins.open", mock_open())

    route.modify_core_config(candidate, admin=None, db=Mock())

    assert _restart_ids(restart_node) == [1, 3]


def test_core_config_put_restarts_all_connected_nodes_for_common_change(configured_route, monkeypatch):
    """Общая настройка применяется ко всем подключённым нодам."""
    route, config, _, restart_node, _ = configured_route
    candidate = copy.deepcopy(config)
    candidate["log"]["logLevel"] = "debug"
    monkeypatch.setattr("builtins.open", mock_open())

    route.modify_core_config(candidate, admin=None, db=Mock())

    assert _restart_ids(restart_node) == [1, 2, 3]


@pytest.mark.parametrize(("before", "after"), [("vless", "dokodemo-door"), ("dokodemo-door", "vless")])
def test_core_config_put_restarts_all_nodes_when_tag_changes_managed_role(configured_route, monkeypatch, before, after):
    """Смена роли тега меняет конфиг даже ноды, которой он не назначен."""
    route, config, _, restart_node, _ = configured_route
    config["inbounds"][0]["protocol"] = before
    route.xray.config = Config(config, api_port=62051)
    candidate = copy.deepcopy(config)
    candidate["inbounds"][0]["protocol"] = after
    monkeypatch.setattr("builtins.open", mock_open())

    route.modify_core_config(candidate, admin=None, db=Mock())

    assert _restart_ids(restart_node) == [1, 2, 3]


def test_core_config_put_restarts_cascade_entry_depending_on_changed_exit(configured_route, monkeypatch):
    """Каскадная entry-нода получает новый порт выхода при изменении его тега."""
    route, config, _, restart_node, _ = configured_route
    candidate = copy.deepcopy(config)
    candidate["inbounds"][0]["port"] = 444
    monkeypatch.setattr("builtins.open", mock_open())
    monkeypatch.setattr(route, "_cascade_dependent_node_ids", lambda db, tags: {2})

    route.modify_core_config(candidate, admin=None, db=Mock())

    assert _restart_ids(restart_node) == [1, 2, 3]


def test_core_config_put_noop_writes_nothing_and_restarts_nothing(configured_route, monkeypatch):
    """Повтор сырого payload сравнивается с нормализованным runtime-конфигом."""
    route, config, restart_core, restart_node, hosts_update = configured_route
    open_mock = mock_open()
    monkeypatch.setattr("builtins.open", open_mock)

    assert route.modify_core_config(copy.deepcopy(config), admin=None, db=Mock()) == config

    open_mock.assert_not_called()
    restart_core.assert_not_called()
    restart_node.assert_not_called()
    hosts_update.assert_not_called()


def test_core_config_put_retries_after_write_failure(configured_route, monkeypatch):
    """Неудачная запись не превращает повтор того же payload в ложный no-op."""
    route, config, restart_core, restart_node, _ = configured_route
    previous = route.xray.config
    candidate = copy.deepcopy(config)
    candidate["inbounds"][0]["port"] = 444
    monkeypatch.setattr("builtins.open", Mock(side_effect=OSError("disk unavailable")))

    with pytest.raises(OSError, match="disk unavailable"):
        route.modify_core_config(candidate, admin=None, db=Mock())

    monkeypatch.setattr("builtins.open", mock_open())
    route.modify_core_config(candidate, admin=None, db=Mock())

    assert route.xray.config != previous
    restart_core.assert_called_once()
    assert _restart_ids(restart_node) == [1, 2, 3]


def test_core_config_put_retries_after_user_config_build_failure(configured_route, monkeypatch):
    """Неудачная сборка пользователей также оставляет повтор доступным."""
    route, config, restart_core, restart_node, _ = configured_route
    candidate = copy.deepcopy(config)
    candidate["inbounds"][0]["port"] = 444
    calls = 0

    def include_db_users(self):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("database unavailable")
        return self

    monkeypatch.setattr(Config, "include_db_users", include_db_users)
    monkeypatch.setattr("builtins.open", mock_open())

    with pytest.raises(OSError, match="database unavailable"):
        route.modify_core_config(candidate, admin=None, db=Mock())

    route.modify_core_config(candidate, admin=None, db=Mock())

    assert restart_core.call_count == 2
    assert _restart_ids(restart_node) == [1, 2, 3]


def test_core_config_put_does_not_ping_unrelated_node(configured_route, monkeypatch):
    """Выбор охвата не делает сетевых проверок нод, не затронутых изменением."""
    route, config, _, restart_node, _ = configured_route
    candidate = copy.deepcopy(config)
    candidate["inbounds"][0]["port"] = 444

    class UnrelatedNode:
        _session_id = "two"
        inbound_tags = {"B"}

        @property
        def connected(self):
            raise AssertionError("selection must not ping an unrelated node")

    route.xray.nodes[2] = UnrelatedNode()
    monkeypatch.setattr("builtins.open", mock_open())

    route.modify_core_config(candidate, admin=None, db=Mock())

    assert _restart_ids(restart_node) == [1, 3]


def test_core_config_put_skips_inbound_excluded_from_node_config(configured_route, monkeypatch):
    """Исключённый каскадом inbound не перезапускает ноду без изменения её конфига."""
    route, config, _, restart_node, _ = configured_route
    candidate = copy.deepcopy(config)
    candidate["inbounds"][0]["port"] = 444
    route.xray.nodes[3].excluded_inbound_tags = {"A"}
    monkeypatch.setattr("builtins.open", mock_open())

    route.modify_core_config(candidate, admin=None, db=Mock())

    assert _restart_ids(restart_node) == [1]


def test_core_config_put_retries_after_rejected_node_restart(configured_route, monkeypatch):
    """Отказ scheduler до постановки рестарта оставляет повтор доступным."""
    route, config, _, restart_node, _ = configured_route
    candidate = copy.deepcopy(config)
    candidate["inbounds"][0]["port"] = 444
    rejected = Future()
    rejected.set_exception(RuntimeError("node scheduler shutdown"))
    monkeypatch.setattr(route.xray, "operations", SimpleNamespace(restart_node=Mock(return_value=rejected)))
    monkeypatch.setattr("builtins.open", mock_open())

    with pytest.raises(RuntimeError, match="node scheduler shutdown"):
        route.modify_core_config(candidate, admin=None, db=Mock())

    monkeypatch.setattr(route.xray, "operations", SimpleNamespace(restart_node=restart_node))
    route.modify_core_config(candidate, admin=None, db=Mock())

    assert _restart_ids(restart_node) == [1, 2, 3]


def test_cascade_dependents_ignore_shadowed_and_non_entry_legacy_rows(route):
    """Охват совпадает с фактическим сборщиком cascade-конфига entry-ноды."""

    class Query:
        def __init__(self, rows):
            self.rows = rows

        def filter(self, *args):
            return self

        def all(self):
            return self.rows

    class DB:
        def __init__(self):
            self.responses = iter(
                [
                    [
                        SimpleNamespace(entry_node_id=1, entry_inbound_tag="ENTRY", cascade_inbound_tag="A"),
                        SimpleNamespace(entry_node_id=2, entry_inbound_tag="OLD", cascade_inbound_tag="A"),
                    ],
                    [
                        SimpleNamespace(entry_node_id=1, entry_inbound_tag="ENTRY", xray_exit_tag="B"),
                        SimpleNamespace(entry_node_id=3, entry_inbound_tag="ENTRY", xray_exit_tag="A"),
                    ],
                    [(1, route.NodeRole.entry), (2, route.NodeRole.direct)],
                ]
            )

        def query(self, *columns):
            return Query(next(self.responses))

    assert route._cascade_dependent_node_ids(DB(), frozenset({"A"})) == {3}


def test_core_config_put_retries_async_failed_node_after_disconnect(configured_route, monkeypatch):
    route, config, _, restart_node, _ = configured_route
    candidate = copy.deepcopy(config)
    candidate["inbounds"][0]["port"] = 444
    failed = Future()
    succeeded = Future()
    succeeded.set_result(None)
    retried = Future()
    retried.set_result(None)
    restart_node.side_effect = [failed, succeeded, retried]
    monkeypatch.setattr("builtins.open", mock_open())

    route.modify_core_config(candidate, admin=None, db=Mock())
    failed.set_result(False)
    route.xray.nodes[1]._session_id = None
    route.modify_core_config(candidate, admin=None, db=Mock())

    assert _restart_ids(restart_node) == [1, 3, 1]


@pytest.mark.parametrize("outcome", ["pending", "exception", "cancelled"])
def test_core_config_put_retries_unfinished_or_failed_restart(configured_route, monkeypatch, outcome):
    route, config, restart_core, restart_node, hosts_update = configured_route
    candidate = copy.deepcopy(config)
    candidate["inbounds"][0]["port"] = 444
    first = Future()
    second = Future()
    second.set_result(None)
    retry = Future()
    retry.set_result(None)
    restart_node.side_effect = [first, second, retry]
    monkeypatch.setattr("builtins.open", mock_open())
    route.modify_core_config(candidate, admin=None, db=Mock())
    if outcome == "exception":
        first.set_exception(RuntimeError("restart failed"))
    elif outcome == "cancelled":
        first.cancel()

    route.modify_core_config(candidate, admin=None, db=Mock())
    route.modify_core_config(candidate, admin=None, db=Mock())

    assert _restart_ids(restart_node) == [1, 3, 1]
    restart_core.assert_called_once()
    hosts_update.assert_called_once()
