"""Сериализация перезапусков главного Xray core."""

from __future__ import annotations

import json
import os
import sys
import threading
from unittest.mock import Mock

os.environ["DEBUG"] = "false"

from tests.test_host_balancing_db import db as _load_panel  # noqa: F401


def test_restart_waits_for_previous_snapshot_instead_of_skipping_it():
    from app.xray.core import XRayCore

    core = object.__new__(XRayCore)
    core._restart_lock = threading.Lock()
    core.restarting = False
    core.config_factory = Mock(side_effect=["first", "second"])
    first_started = threading.Event()
    allow_first = threading.Event()
    applied: list[str] = []

    core.stop = Mock()

    def start(config):
        if config == "first":
            first_started.set()
            assert allow_first.wait(timeout=1)
        applied.append(config)

    core.start = start
    first = threading.Thread(target=core.restart, args=("stale-first",))
    second = threading.Thread(target=core.restart, args=("stale-second",))

    first.start()
    assert first_started.wait(timeout=1)
    second.start()
    second.join(timeout=0.05)
    assert second.is_alive()

    allow_first.set()
    first.join(timeout=1)
    second.join(timeout=1)

    assert applied == ["first", "second"]
    assert core.config_factory.call_count == 2
    assert core.restarting is False


def test_health_restart_waiting_for_manual_restart_does_not_restart_running_core():
    from app.xray.core import XRayCore

    class RunningProcess:
        @staticmethod
        def poll():
            return None

    core = object.__new__(XRayCore)
    core._restart_lock = threading.Lock()
    core.restarting = False
    core.config_factory = Mock(return_value="fresh")
    core.process = RunningProcess()
    manual_start_entered = threading.Event()
    allow_manual_start = threading.Event()
    starts: list[str] = []

    def stop():
        core.process = None

    def start(config):
        starts.append(config)
        manual_start_entered.set()
        assert allow_manual_start.wait(timeout=1)
        core.process = RunningProcess()

    core.stop = stop
    core.start = start
    manual = threading.Thread(target=core.restart)
    health_results = []
    health = threading.Thread(target=lambda: health_results.append(core.restart(only_if_stopped=True)))

    manual.start()
    assert manual_start_entered.wait(timeout=1)
    health.start()
    health.join(timeout=0.05)
    assert health.is_alive()

    allow_manual_start.set()
    manual.join(timeout=1)
    health.join(timeout=1)

    assert starts == ["fresh"]
    assert core.config_factory.call_count == 1
    assert health_results == [None]


def test_start_does_not_change_config_returned_for_node_restarts(monkeypatch):
    from app.xray.core import XRayCore

    class Config(dict):
        def to_json(self):
            return json.dumps(self)

    process = Mock()
    core = object.__new__(XRayCore)
    core.process = None
    core.inbound_filter = None
    core.executable_path = "/usr/bin/xray"
    core._env = {}
    core.version = "test"
    core._on_start_funcs = []
    core._XRayCore__capture_process_logs = Mock()
    monkeypatch.setattr(sys.modules[XRayCore.__module__].subprocess, "Popen", Mock(return_value=process))
    config = Config(log={"logLevel": "none"})

    core.start(config)

    assert config["log"]["logLevel"] == "none"
    process.stdin.write.assert_called_once_with('{"log": {"logLevel": "warning"}}')
