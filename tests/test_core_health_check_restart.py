"""Когда health-check перезапускает Xray на ноде (NPVPN-2663).

Рестарт рвёт всех клиентов. Раньше хватало одного ответа API дольше 2 секунд, и занятая
нода перезапускалась десятки раз в сутки, хотя Xray на ней был жив.
"""

from unittest.mock import MagicMock, PropertyMock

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

        def busy(self, value):
            job.xray.operations.is_connect_in_progress.return_value = value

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


def test_xray_that_died_right_after_restart_is_not_left_waiting(health):
    """Пауза защищает только занятый Xray: упавший поднимаем и во время неё."""
    health.api_silent()
    health.ticks(FAILURES)
    health.node.started = False
    health.ticks(1)
    assert health.restart.call_count == 2


def test_no_second_restart_after_someone_elses(health):
    """Админ сохранил конфиг, нода перезапускается: клиентов не рвём второй раз."""
    health.api_silent()
    health.ticks(FAILURES - 1)
    health.busy(True)
    health.ticks(1)
    health.busy(False)
    health.ticks(COOLDOWN // TICK + FAILURES - 2)
    health.restart.assert_not_called()
    health.ticks(1)
    health.restart.assert_called_once()


def test_reconnect_resets_the_count(health):
    """До обрыва связи было 5 неудач: после переподключения они уже не «подряд»."""
    health.api_silent()
    health.ticks(FAILURES - 1)
    health.node.connected = False
    health.ticks(1)
    health.node.connected = True
    health.ticks(FAILURES - 1)
    health.restart.assert_not_called()


def test_error_status_resets_the_count(health, job):  # noqa: F811
    """То же, если нода побывала в error и её переподключили заново."""
    dbnode = job.crud.get_nodes.return_value[0]
    health.api_silent()
    health.ticks(FAILURES - 1)
    dbnode.status = _NodeStatus.error
    health.ticks(1)
    dbnode.status = _NodeStatus.connected
    health.ticks(FAILURES - 1)
    health.restart.assert_not_called()


@pytest.mark.parametrize("source", ["rest", "transport"])
def test_other_failures_also_wait_and_do_not_stop_other_nodes(health, job, source):  # noqa: F811
    """Молчит сам сервис ноды или нет связи: тоже ждём порог, соседнюю ноду проверяем."""

    class SilentNode(MagicMock):
        pass

    silent = SilentNode()
    silent.connected = True
    if source == "rest":
        type(silent).started = PropertyMock(side_effect=job.NodeAPIError("read timeout"))
    else:
        silent.started = True
        silent.api.get_sys_stats.side_effect = ConnectionError("Node is not connected")
    job.crud.get_nodes.return_value.insert(0, _DBNode(2, _NodeStatus.connected))
    job.xray.nodes[2] = silent

    health.ticks(FAILURES - 1)
    health.restart.assert_not_called()
    assert health.node.api.get_sys_stats.call_count == FAILURES - 1
    health.ticks(1)
    health.restart.assert_called_once_with(2, manual=False)


def test_restart_reason_is_visible_on_prod(health, job, monkeypatch):  # noqa: F811
    """Причина рестарта — WARNING: на проде уровень INFO, DEBUG там не виден."""
    warnings = []
    monkeypatch.setattr(job.logger, "warning", lambda message, *_args: warnings.append(message))
    health.api_silent()
    health.ticks(FAILURES)
    assert len(warnings) == 2
    assert "wait, no restart" in warnings[0]
    assert "Deadline Exceeded" in warnings[1] and "restart Xray" in warnings[1]


def test_recovery_without_restart_is_logged(health, job, monkeypatch):  # noqa: F811
    """По этой строке видно, сколько рестартов правка предотвратила."""
    infos = []
    monkeypatch.setattr(job.logger, "info", lambda message, *_args: infos.append(message))
    health.api_silent()
    health.ticks(3)
    health.api_ok()
    health.ticks(2)
    assert len(infos) == 1
    assert "after 3 failed checks" in infos[0]
