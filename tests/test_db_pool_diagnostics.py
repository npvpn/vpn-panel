from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from json import loads
from threading import Event

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.exc import OperationalError, TimeoutError
from sqlalchemy.pool import QueuePool

from app.utils import db_pool_diagnostics
from app.utils.db_pool_diagnostics import PoolDiagnostics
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
