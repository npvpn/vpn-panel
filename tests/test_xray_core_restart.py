"""Сериализация перезапусков главного Xray core."""

from __future__ import annotations

import os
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
