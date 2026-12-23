"""Когда health-check перезапускает Xray на ноде (NPVPN-2663).

Рестарт рвёт всех клиентов. Раньше хватало одного ответа API дольше 2 секунд, и занятая
нода перезапускалась десятки раз в сутки, хотя Xray на ней был жив.
"""

import pytest

from tests.test_core_health_check_wave import _arrange, _DBNode, _NodeStatus
from tests.test_core_health_check_wave import job as job  # noqa: F401 - фикстура

NODE_ID = 1
TICK = 10
FAILURES = 6
COOLDOWN = 120


@pytest.fixture
def health(job, monkeypatch):  # noqa: F811
    """Одна подключённая нода и ручные часы: каждый тик — плюс 10 секунд."""
    _arrange(job, [_DBNode(NODE_ID, _NodeStatus.connected)])
    monkeypatch.setattr(job, "XRAY_NODE_API_FAILURES_BEFORE_RESTART", FAILURES)
    monkeypatch.setattr(job, "XRAY_NODE_API_RESTART_COOLDOWN", COOLDOWN)
    clock = [1_000_000.0]
    monkeypatch.setattr(job.time, "time", lambda: clock[0])

    class Health:
        node = job.xray.nodes[NODE_ID]
        restart = job.xray.operations.restart_node

        def api_silent(self):
            self.node.api.get_sys_stats.side_effect = job.xray_exc.XrayError("Deadline Exceeded")

        def api_ok(self):
            self.node.api.get_sys_stats.side_effect = None

        def ticks(self, count):
            for _ in range(count):
                clock[0] += TICK
                job.core_health_check()

    return Health()


def test_busy_xray_is_not_restarted(health):
    """API молчит меньше порога: нода занята, клиентов не рвём."""
    health.api_silent()
    health.ticks(FAILURES - 1)
    health.restart.assert_not_called()


def test_hung_xray_is_restarted_after_threshold(health):
    """API молчит порог подряд: Xray завис, рестарт ровно один."""
    health.api_silent()
    health.ticks(FAILURES)
    health.restart.assert_called_once_with(NODE_ID, manual=False)


def test_one_answer_resets_the_count(health):
    """Неудачи считаются только подряд, а не накапливаются за день."""
    health.api_silent()
    health.ticks(FAILURES - 1)
    health.api_ok()
    health.ticks(1)
    health.api_silent()
    health.ticks(FAILURES - 1)
    health.restart.assert_not_called()


def test_stopped_xray_is_restarted_at_once(health):
    """Xray не запущен (упал, OOM): ждать нечего, рестарт на первой же проверке."""
    health.node.started = False
    health.ticks(1)
    health.restart.assert_called_once_with(NODE_ID, manual=False)


def test_no_restart_loop_while_clients_reconnect(health):
    """После рестарта клиенты возвращаются разом, API снова молчит: это не повод для второго."""
    health.api_silent()
    health.ticks(FAILURES)
    health.ticks(COOLDOWN // TICK + FAILURES - 2)
    health.restart.assert_called_once()
    health.ticks(1)
    assert health.restart.call_count == 2


def test_restart_reason_is_visible_on_prod(health, job, monkeypatch):  # noqa: F811
    """Причина рестарта — WARNING: на проде уровень INFO, DEBUG там не виден."""
    warnings = []
    monkeypatch.setattr(job.logger, "warning", lambda message, *_args: warnings.append(message))
    health.api_silent()
    health.ticks(FAILURES)
    assert len(warnings) == 1
    assert "Deadline Exceeded" in warnings[0]
