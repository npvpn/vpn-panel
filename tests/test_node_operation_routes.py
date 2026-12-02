"""Ручные команды принимаются независимо от фонового worker и учёта."""

from __future__ import annotations

import importlib
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import BackgroundTasks, HTTPException

from app.models.node import NodeStatus
from app.xray.node_operations import NodeOperationScheduler, OperationKind
from tests.test_node_operations import Executor


def load_route(monkeypatch):
    share = types.ModuleType("app.subscription.share")
    share.generate_v2ray_links = lambda *_args, **_kwargs: []
    with monkeypatch.context() as patch:
        patch.setitem(sys.modules, "app.subscription.share", share)
        spec = importlib.util.spec_from_file_location(
            "node_routes_test", Path(__file__).parents[1] / "app/routers/node.py"
        )
        route = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(route)
    operations = importlib.import_module("app.xray.operations")
    monkeypatch.setattr(route.xray, "operations", operations, raising=False)
    monkeypatch.setattr(route.xray, "nodes", {}, raising=False)
    monkeypatch.setattr(route.xray, "hosts", SimpleNamespace(update=Mock()), raising=False)
    monkeypatch.setattr(route, "crud", Mock())
    monkeypatch.setattr(route.node_lifecycle, "crud", route.crud)
    return route, operations


def test_delete_is_accepted_during_running_background_operation(monkeypatch):
    route, operations = load_route(monkeypatch)
    from app.utils.usage_runtime import UsageState

    state = UsageState()
    monkeypatch.setattr(route.node_lifecycle, "usage_state", state)
    monkeypatch.setattr(operations, "usage_state", state)
    executor = Executor()
    scheduler = NodeOperationScheduler(executor, Mock(), lambda: {}, concurrency=1)
    monkeypatch.setattr(operations, "get_node_scheduler", lambda: scheduler)
    node = SimpleNamespace(id=7, name="test", deletion_pending=False, status=NodeStatus.connected)
    db = Mock()
    db.get.return_value = node

    def execute(_node_id, kind, _config):
        if kind is OperationKind.SOFT:
            assert route.remove_node(node, db, Mock()) == {"deletion_pending": True}
            assert node.deletion_pending and node.status is NodeStatus.disabled
            assert not executor.jobs
            scheduler.check_current(node.id)
        return True

    scheduler.execute = execute
    background = scheduler.request(node.id, OperationKind.SOFT)
    executor.run()
    assert background.result() is False
    executor.run()
    db.commit.assert_called_once()


def test_delete_with_an_active_route_leaves_node_running(monkeypatch):
    route, operations = load_route(monkeypatch)
    scheduler = NodeOperationScheduler(Executor(), Mock(), lambda: {}, concurrency=1)
    monkeypatch.setattr(operations, "get_node_scheduler", lambda: scheduler)
    node = SimpleNamespace(id=7, name="test", deletion_pending=False, status=NodeStatus.connected)
    db = Mock()
    db.get.return_value = node
    route.crud.get_removable_routes.side_effect = route.RouteNodeConflict("Отключите управляемый маршрут")

    with pytest.raises(HTTPException) as exc:
        route.remove_node(node, db, Mock())

    assert exc.value.status_code == 409
    assert not node.deletion_pending
    assert node.status is NodeStatus.connected
    db.commit.assert_not_called()
    assert not scheduler.pending(7)


def test_delete_cannot_interrupt_route_admission_before_reserve(monkeypatch):
    route, operations = load_route(monkeypatch)
    scheduler = NodeOperationScheduler(Executor(), Mock(), lambda: {}, concurrency=1)
    monkeypatch.setattr(operations, "get_node_scheduler", lambda: scheduler)
    node = SimpleNamespace(id=7, name="test", deletion_pending=False, status=NodeStatus.connected)
    db = Mock()
    db.get.return_value = node

    with scheduler.mutation(node.id), pytest.raises(HTTPException) as exc:
        route.remove_node(node, db, Mock())

    assert exc.value.status_code == 409
    assert not node.deletion_pending
    assert node.status is NodeStatus.connected
    db.commit.assert_not_called()


def test_queued_edit_cancels_old_intent_and_does_not_execute_it(monkeypatch):
    route, operations = load_route(monkeypatch)
    executor = Executor()
    execute = Mock()
    scheduler = NodeOperationScheduler(executor, execute, lambda: {}, concurrency=1)
    monkeypatch.setattr(operations, "get_node_scheduler", lambda: scheduler)
    monkeypatch.setattr(operations, "remove_node", Mock())
    old = scheduler.request(7, OperationKind.SOFT)
    node = SimpleNamespace(id=7, name="test", status=NodeStatus.disabled)
    route.crud.update_node.return_value = node
    route.modify_node(Mock(), BackgroundTasks(), node, Mock(), Mock())
    assert old.cancelled()
    executor.run()
    execute.assert_not_called()
    route.crud.update_node.assert_called_once()


def test_successful_edit_retires_prior_usage_generation(monkeypatch):
    route, operations = load_route(monkeypatch)
    from app.utils.usage_runtime import UsageState

    state = UsageState(clock=lambda: 100)
    assert hasattr(route.node_lifecycle, "usage_state"), "Mutation должна инвалидировать freshness"
    monkeypatch.setattr(route.node_lifecycle, "usage_state", state)
    old = state.observe_nodes({7: "test"})
    scheduler = NodeOperationScheduler(Executor(), lambda *_: None, lambda: {}, concurrency=1)
    monkeypatch.setattr(operations, "get_node_scheduler", lambda: scheduler)
    monkeypatch.setattr(operations, "remove_node", Mock())
    node = SimpleNamespace(id=7, name="test", status=NodeStatus.disabled)
    route.crud.update_node.return_value = node
    route.modify_node(Mock(), BackgroundTasks(), node, Mock(), Mock())
    assert state.snapshot()["nodes"] == []
    state.observe_nodes({7: "test"})
    state.mark_success(7, "user", old[7])
    assert all(row["last_success"] == 0 for row in state.snapshot()["nodes"])


def test_collection_during_transport_removal_cannot_refresh_after_edit(monkeypatch):
    route, operations = load_route(monkeypatch)
    from app.utils.usage_runtime import UsageState

    state = UsageState(clock=lambda: 100)
    old_epoch = state.observe_nodes({7: "test"})[7]
    monkeypatch.setattr(route.node_lifecycle, "usage_state", state)
    scheduler = NodeOperationScheduler(Executor(), lambda *_: None, lambda: {}, concurrency=1)
    monkeypatch.setattr(operations, "get_node_scheduler", lambda: scheduler)
    old_results = []

    def remove(_node):
        # DB metadata already committed, old transport can still return stats
        # while a synchronous disconnect is in progress.
        old_results.append(state.observe_nodes({7: "test"}, revision=state.metadata_revision()).get(7))

    monkeypatch.setattr(operations, "remove_node", remove)
    node = SimpleNamespace(id=7, name="test", status=NodeStatus.disabled)
    route.crud.update_node.return_value = node
    route.modify_node(Mock(), BackgroundTasks(), node, Mock(), Mock())
    assert not old_results
    scheduler.execute = lambda node_id, *_: operations.remove_node(node_id)
    scheduler.executor.run()
    state.resume(7)
    assert old_results == [None]
    fresh = state.observe_nodes({7: "test"})[7]
    state.mark_success(7, "user", old_epoch)
    assert all(row["last_success"] == 0 for row in state.snapshot()["nodes"])
    state.mark_success(7, "user", fresh)
    assert any(row["last_success"] == 100 for row in state.snapshot()["nodes"])


@pytest.mark.parametrize("deletion_pending", [True, False])
def test_reconnect_rejects_inactive_node_without_setting_apply_pending(monkeypatch, deletion_pending):
    route, operations = load_route(monkeypatch)
    scheduler = NodeOperationScheduler(Executor(), Mock(), lambda: {}, concurrency=1)
    monkeypatch.setattr(operations, "get_node_scheduler", lambda: scheduler)
    node = SimpleNamespace(id=7, status=NodeStatus.disabled, deletion_pending=deletion_pending)
    db = Mock()
    db.get.return_value = node

    with pytest.raises(HTTPException) as exc:
        route.reconnect_node(dbnode=node, db=db, _=Mock())
    assert exc.value.status_code == 409
    route.crud.prepare_node_apply.assert_not_called()
    db.commit.assert_not_called()
    assert not scheduler.pending(7)


def test_delete_persists_intent_before_inflight_accounting_finishes(monkeypatch):
    route, operations = load_route(monkeypatch)
    from app.utils.usage_runtime import StaleObservationError, UsageState

    state = UsageState()
    epoch = state.observe_nodes({7: "test"})[7]
    release = state.acquire_collection(7, epoch)
    monkeypatch.setattr(route.node_lifecycle, "usage_state", state)
    monkeypatch.setattr(operations, "usage_state", state)
    executor = Executor()
    execute = Mock()
    scheduler = NodeOperationScheduler(executor, execute, lambda: {}, concurrency=1)
    monkeypatch.setattr(operations, "get_node_scheduler", lambda: scheduler)
    node = SimpleNamespace(id=7, name="test", deletion_pending=False, status=NodeStatus.connected)
    db = Mock()
    db.get.return_value = node
    previous = scheduler.request(7, OperationKind.SOFT)
    try:
        assert route.remove_node(node, db, Mock()) == {"deletion_pending": True}
        assert node.deletion_pending and node.status is NodeStatus.disabled
        with pytest.raises(StaleObservationError):
            state.acquire_collection(7, epoch)
        executor.run()
        execute.assert_not_called()
        assert previous.cancelled() and not executor.jobs
        db.commit.assert_called_once()
    finally:
        release()
    executor.run()
    execute.assert_called_once()
    assert execute.call_args.args[:2] == (7, OperationKind.DELETE)
