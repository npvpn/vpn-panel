"""Log streams authorize off the event loop and release DB before accept."""

import importlib.util
import sys
import threading
from collections import deque
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import anyio
import httpx
import pytest
from fastapi import Depends, FastAPI
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import QueuePool

from tests.test_host_balancing_db import Base  # noqa: F401 — ORM bootstrap without network discovery


@pytest.fixture(params=["core", "node"])
def route(request, monkeypatch):
    import app.db as database
    import app.db.base as database_base

    engine = create_engine(
        "sqlite://",
        poolclass=QueuePool,
        pool_size=2,
        max_overflow=0,
        pool_timeout=0.1,
        connect_args={"check_same_thread": False},
    )
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(database_base, "engine", engine)
    runtime = SimpleNamespace(core=SimpleNamespace(get_logs=lambda: nullcontext(deque())), nodes={})
    runtime.nodes[1] = SimpleNamespace(connected=True, get_logs=lambda: nullcontext(deque()))
    monkeypatch.setattr(sys.modules["app"], "xray", runtime, raising=False)
    monkeypatch.setattr(sys.modules["app.xray"], "XRayConfig", Mock(), raising=False)
    name = request.param
    spec = importlib.util.spec_from_file_location(
        f"{name}_websocket_under_test", Path(__file__).parents[1] / f"app/routers/{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    yield module, engine.pool, name
    assert engine.pool.checkedout() == 0
    engine.dispose()


@pytest.mark.parametrize("token,expected", [("sudo", "websocket.accept"), ("admin", 4403), ("bad", 4401)])
def test_log_auth_does_not_hold_connection_or_block_loop(route, monkeypatch, token, expected):
    import app.db as database
    from app.db.request_admission import _request_limiter

    module, pool, name = route
    api = FastAPI()
    api.include_router(module.router)
    worker_threads = []

    @api.get("/probe")
    def probe(db=Depends(database.get_db)):
        return {"value": db.execute(text("SELECT 2")).scalar_one()}

    def authenticate(value, db):
        worker_threads.append(threading.get_ident())
        assert db.execute(text("SELECT 1")).scalar_one() == 1
        return None if value == "bad" else module.Admin(username=value, is_sudo=value == "sudo")

    monkeypatch.setattr(module.Admin, "get_admin", authenticate)

    async def scenario():
        anyio.to_thread.current_default_thread_limiter().total_tokens = 2
        loop_thread = threading.get_ident()
        messages = []
        incoming = [{"type": "websocket.connect"}, {"type": "websocket.disconnect", "code": 1000}]

        async def receive():
            return incoming.pop(0)

        async def send(message):
            assert pool.checkedout() == 0
            assert _request_limiter().borrowed_tokens == 0
            if message["type"] == "websocket.accept":
                # The stream is still open; even a one-slot admission budget
                # must permit an unrelated HTTP request to use the database.
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://panel") as client:
                    response = await client.get("/probe")
                    assert response.json() == {"value": 2}
            messages.append(message)

        await api(
            {
                "type": "websocket",
                "path": "/api/core/logs" if name == "core" else "/api/node/1/logs",
                "query_string": f"token={token}".encode(),
                "headers": [],
                "scheme": "ws",
                "server": ("panel", 80),
                "client": ("127.0.0.1", 1),
                "root_path": "",
            },
            receive,
            send,
        )
        assert worker_threads and all(worker != loop_thread for worker in worker_threads)
        if expected == "websocket.accept":
            assert messages[0]["type"] == expected
        else:
            assert messages == [
                {
                    "type": "websocket.close",
                    "code": expected,
                    "reason": "Unauthorized" if expected == 4401 else "You're not allowed",
                }
            ]

    anyio.run(scenario)


@pytest.mark.parametrize("connected,expected", [(None, 4404), (False, 4400)])
@pytest.mark.parametrize("route", ["node"], indirect=True)
def test_node_errors_keep_close_codes_after_short_auth(route, monkeypatch, connected, expected):
    module, pool, name = route
    if connected is None:
        module.xray.nodes.clear()
    else:
        module.xray.nodes[1].connected = connected

    def authenticate(token, db):
        assert token == "sudo"
        return module.Admin(username="sudo", is_sudo=True)

    monkeypatch.setattr(module.Admin, "get_admin", authenticate)
    api = FastAPI()
    api.include_router(module.router)

    async def scenario():
        messages = []

        async def receive():
            return {"type": "websocket.connect"}

        async def send(message):
            assert pool.checkedout() == 0
            messages.append(message)

        await api(
            {
                "type": "websocket",
                "path": "/api/node/1/logs",
                "query_string": b"",
                "headers": [(b"authorization", b"Bearer sudo")],
                "scheme": "ws",
            },
            receive,
            send,
        )
        assert messages[0]["code"] == expected

    anyio.run(scenario)


def test_websocket_auth_waits_before_entering_worker_or_database(route, monkeypatch, caplog):
    import asyncio

    from app.db.request_admission import db_request_slot

    module, pool, name = route
    calls = []

    def authenticate(token, db):
        calls.append(token)
        return module.Admin(username="sudo", is_sudo=True)

    monkeypatch.setattr(module.Admin, "get_admin", authenticate)
    api = FastAPI()
    api.include_router(module.router)

    async def scenario():
        anyio.to_thread.current_default_thread_limiter().total_tokens = 2

        async def connect():
            messages = []
            incoming = [{"type": "websocket.connect"}, {"type": "websocket.disconnect", "code": 1000}]

            async def receive():
                return incoming.pop(0)

            async def send(message):
                messages.append(message)

            await api(
                {
                    "type": "websocket",
                    "path": "/api/core/logs" if name == "core" else "/api/node/1/logs",
                    "query_string": b"token=sudo",
                    "headers": [],
                    "scheme": "ws",
                },
                receive,
                send,
            )
            return messages

        async with db_request_slot():
            messages = await asyncio.create_task(connect())
            assert messages[0]["code"] == 1013
            assert calls == []
            assert pool.checkedout() == 0
        assert (await connect())[0]["type"] == "websocket.accept"
        assert calls == ["sudo"]

    anyio.run(scenario)
    assert "transport=websocket route=/api/" in caplog.text
