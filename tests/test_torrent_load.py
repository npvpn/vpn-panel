"""Контракт локального нагрузочного стенда."""

import json
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).parents[1] / "scripts/loadtest.py"


def test_rejects_excessive_load_before_starting_xray():
    """Проверяем общий предел, даже если отдельно параметры допустимы."""
    result = subprocess.run(
        [sys.executable, SCRIPT, "--users", "300", "--connections", "10"], capture_output=True, text=True
    )
    assert result.returncode == 2
    assert "1000" in result.stderr


def test_local_plan_is_isolated_and_distinguishes_accounts():
    """Общий и персональный маршрут обслуживают одинаковое число клиентов."""
    for mode, count in (("shared", 1), ("personal", 100)):
        plan = json.loads(subprocess.check_output([sys.executable, SCRIPT, "--plan", "--users", "100", "--mode", mode]))
        assert plan["accounts"] == 100
        assert plan["exit_accounts"] == count
        assert plan["connections"] == 100
        assert plan["host"] == "127.0.0.1"


def test_real_local_cascade_verifies_each_identity():
    """Проверяем реальные журналы обеих сторон на синтетических UUID."""
    import os

    import pytest

    core = os.getenv("LOADTEST_XRAY")
    if not core:
        pytest.skip("set LOADTEST_XRAY inside isolated network namespace")
    for mode, expected in (("shared", 1), ("personal", 4)):
        report = json.loads(
            subprocess.check_output(
                [
                    sys.executable,
                    SCRIPT,
                    "--xray",
                    core,
                    "--users",
                    "4",
                    "--registered",
                    "40",
                    "--connections",
                    "2",
                    "--seconds",
                    "1",
                    "--mode",
                    mode,
                ],
                timeout=60,
            )
        )
        assert report["connections"] == 8
        assert report["entry_verified"] == 4
        assert report["exit_verified"] == expected
        assert report["replies"] >= 8
        assert report["mbps"] > 0
