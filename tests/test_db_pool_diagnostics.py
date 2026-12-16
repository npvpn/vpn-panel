import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from json import loads
from threading import Event, get_ident
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import OperationalError, TimeoutError
from sqlalchemy.orm import Session
from sqlalchemy.pool import QueuePool

from app.utils import db_pool_diagnostics
from app.utils.db_pool_diagnostics import DiagnosticQueuePool, PoolDiagnostics
from app.utils.request_context import request_scope_var


def _snapshots(caplog):
    marker = "[db.pool.snapshot] "
    return [loads(message.removeprefix(marker)) for message in caplog.messages if message.startswith(marker)]


def test_saturation_and_checkout_timeout_record_current_connection_owners(caplog, monkeypatch):
    """Исчерпанный пул сохраняет маршруты, возраст соединений и стеки даже без HTTP-ответа."""
    engine = create_engine(
        "sqlite://",
        poolclass=QueuePool,
        pool_size=2,
        max_overflow=0,
        pool_timeout=0.01,
        connect_args={"check_same_thread": False},
    )
    diagnostics = PoolDiagnostics(engine, capacity=2)
    monkeypatch.setattr(db_pool_diagnostics, "_MAX_STACK_GROUPS", 1)
    entered_sql = Event()
    release_sql = Event()
    api = FastAPI()

    @event.listens_for(engine, "connect")
    def install_function(connection, _record):
        def block_sql(_value):
            entered_sql.set()
            return release_sql.wait(timeout=5)

        connection.create_function("block_sql", 1, block_sql)

    @api.middleware("http")
    async def keep_scope(request, call_next):
        scope_token = request_scope_var.set(request.scope)
        try:
            return await call_next(request)
        finally:
            request_scope_var.reset(scope_token)

    @api.get("/sub/{token}")
    def read_subscription(token: str):
        with engine.connect() as conn:
            conn.exec_driver_sql("SELECT block_sql(?)", (token,))
        return {"ok": True}

    try:
        with TestClient(api) as client, ThreadPoolExecutor(max_workers=1) as threads:
            future = threads.submit(client.get, "/sub/private-query-value")
            try:
                assert entered_sql.wait(timeout=5)
                assert _snapshots(caplog) == []
                with engine.connect():
                    for _ in range(2):
                        with pytest.raises(TimeoutError):
                            engine.connect()
                        diagnostics.record_timeout()
            finally:
                release_sql.set()
            assert future.result(timeout=5).status_code == 200

        saturated, timed_out = _snapshots(caplog)
        assert [saturated["reason"], timed_out["reason"]] == ["saturated", "checkout_timeout"]
        for snapshot in (saturated, timed_out):
            assert snapshot["capacity"] == snapshot["checked_out"] == 2
            owner = snapshot["oldest_owners"][0]
            assert owner["route"] == "/sub/{token}"
            assert owner["active_sql"] == "SELECT"
            assert owner["sql_thread"] == owner["checkout_thread"]
            assert owner["held_ms"] >= owner["sql_ms"] >= 0
            assert any(
                owner["sql_thread"] in group["thread_ids"]
                and any(frame.endswith(":block_sql") for frame in group["frames"])
                for group in snapshot["stack_groups"]
            )
        assert "private" not in caplog.text
        assert engine.pool.checkedout() == 0
    finally:
        engine.dispose()


def test_pool_snapshot_keeps_only_live_checkouts_after_sql_error_and_detach(caplog):
    """Ошибка SQL очищает выполняемый запрос, а detach возвращает слот пула."""
    engine = create_engine("sqlite://", poolclass=QueuePool, pool_size=3, max_overflow=0)
    diagnostics = PoolDiagnostics(engine, capacity=3)
    try:
        with engine.connect() as detached, engine.connect() as connection:
            detached.detach()
            with pytest.raises(OperationalError):
                connection.exec_driver_sql("SELECT * FROM missing_table")
            with engine.connect():
                assert _snapshots(caplog) == []
                with engine.connect():
                    (snapshot,) = _snapshots(caplog)
                    assert snapshot["checked_out"] == 3
                    assert all(owner["active_sql"] is None for owner in snapshot["oldest_owners"])
        diagnostics.record_timeout()
        assert _snapshots(caplog)[-1]["oldest_owners"] == []
    finally:
        engine.dispose()


def test_snapshot_prioritizes_active_sql_beyond_the_owner_limit(caplog, monkeypatch):
    """Стек активного запроса виден, даже если его владельца нет среди 50 старейших."""
    engine = create_engine(
        "sqlite://",
        poolclass=QueuePool,
        pool_size=51,
        max_overflow=0,
        pool_timeout=0.01,
        connect_args={"check_same_thread": False},
    )
    diagnostics = PoolDiagnostics(engine, capacity=51)
    entered_sql = Event()
    release_sql = Event()
    caller_thread = get_ident()

    def frames_with_caller_first():
        frames = sys._current_frames()
        return {caller_thread: frames.pop(caller_thread), **frames}

    monkeypatch.setattr(
        db_pool_diagnostics, "sys", SimpleNamespace(_getframe=sys._getframe, _current_frames=frames_with_caller_first)
    )
    monkeypatch.setattr(db_pool_diagnostics, "_MAX_STACK_GROUPS", 1)

    @event.listens_for(engine, "before_cursor_execute")
    def block_sql(*_args):
        entered_sql.set()
        assert release_sql.wait(timeout=5)

    def run_query():
        with engine.connect() as conn:
            conn.exec_driver_sql("SELECT 1")
        return get_ident()

    try:
        with ExitStack() as idle, ThreadPoolExecutor(max_workers=1) as threads:
            for _ in range(50):
                idle.enter_context(engine.connect())
            query = threads.submit(run_query)
            try:
                assert entered_sql.wait(timeout=5)
                with pytest.raises(TimeoutError):
                    engine.connect()
                diagnostics.record_timeout()
                snapshot = _snapshots(caplog)[-1]
            finally:
                release_sql.set()
            query_thread = query.result(timeout=5)

        assert snapshot["reason"] == "checkout_timeout"
        assert len(snapshot["oldest_owners"]) == 50
        assert all(owner["active_sql"] is None for owner in snapshot["oldest_owners"])
        (group,) = snapshot["stack_groups"]
        assert query_thread in group["thread_ids"]
        assert any(frame.endswith(":block_sql") for frame in group["frames"])
    finally:
        engine.dispose()


def test_detach_keeps_the_new_owner_if_the_slot_was_already_reused(caplog):
    """Обработчик detach сохраняет владельца повторно выданного слота."""
    engine = create_engine("sqlite://", poolclass=QueuePool, pool_size=1, max_overflow=0)
    try:
        with ExitStack() as stack:

            @event.listens_for(engine, "detach")
            def reuse_slot(_connection, _record):
                stack.enter_context(engine.connect())

            diagnostics = PoolDiagnostics(engine, capacity=1)
            with engine.connect() as original:
                original.detach()
                diagnostics.record_timeout()
                assert _snapshots(caplog)[-1]["checked_out"] == 1
    finally:
        engine.dispose()


@pytest.mark.parametrize("direct", [False, True])
def test_timeout_after_commit_and_direct_checkout_are_recorded(caplog, direct):
    """Повторное получение соединения и прямой checkout фиксируют тайм-аут."""
    engine = create_engine("sqlite://", poolclass=DiagnosticQueuePool, pool_size=1, max_overflow=0, pool_timeout=0.01)
    PoolDiagnostics(engine, capacity=1)
    try:
        with Session(engine) as db:
            db.execute(text("SELECT 1"))
            db.commit()
            with engine.connect():
                with pytest.raises(TimeoutError):
                    if direct:
                        engine.connect()
                    else:
                        db.execute(text("SELECT 1"))
                assert _snapshots(caplog)[-1]["reason"] == "checkout_timeout"
    finally:
        engine.dispose()


def test_saturation_freezes_owners_before_concurrent_checkin(caplog):
    """Возврат соединения после обнаружения насыщения не меняет снимок."""
    engine = create_engine("sqlite://", poolclass=QueuePool, pool_size=2, max_overflow=0)
    diagnostics = PoolDiagnostics(engine, capacity=2)
    first = engine.connect()
    lock = diagnostics._lock

    class ReleaseOnUnlock:
        released = False

        def __enter__(self):
            lock.acquire()

        def __exit__(self, *_args):
            should_release = not self.released and len(diagnostics._leases) == 2
            if should_release:
                self.released = True
            lock.release()
            if should_release:
                first.close()

    diagnostics._lock = ReleaseOnUnlock()
    try:
        with engine.connect():
            snapshot = _snapshots(caplog)[-1]
            assert snapshot["reason"] == "saturated"
            assert snapshot["checked_out"] == len(snapshot["oldest_owners"]) == 2
    finally:
        first.close()
        engine.dispose()
