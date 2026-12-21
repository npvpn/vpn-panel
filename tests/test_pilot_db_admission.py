"""Node RPC must not retain the shared DB admission after authentication."""

import asyncio
import importlib.util
from pathlib import Path

import anyio
import httpx
import pytest
from fastapi import Depends, FastAPI

from tests.test_db_request_admission import database, pool  # noqa: F401 — shared in-memory DB fixtures


@pytest.fixture
def pilot(monkeypatch, database):
    spec = importlib.util.spec_from_file_location(
        "pilot_admission_under_test", Path(__file__).parents[1] / "app/routers/haproxy_pilot.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(
        module.Admin,
        "get_admin",
        lambda token, db: None if token == "bad" else module.Admin(username=token, is_sudo=token == "sudo"),
    )
    return module


def test_slow_node_rpc_does_not_block_database_requests(pool, database, pilot):
    api = FastAPI()

    async def scenario():
        anyio.to_thread.current_default_thread_limiter().total_tokens = 2
        entered = asyncio.Event()
        release = asyncio.Event()

        @api.get("/rpc")
        async def rpc(operator: str = Depends(pilot.pilot_operator)):
            assert operator == "sudo"
            entered.set()
            await release.wait()
            return {"ok": True}

        @api.get("/probe")
        def probe(db=Depends(database.get_db)):
            return {"ok": True}

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://panel") as client:
            pending = asyncio.create_task(client.get("/rpc", headers={"Authorization": "Bearer sudo"}))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                assert pool.checkedout() == 0
                response = await client.get("/probe")
            finally:
                release.set()
                await pending
            assert response.status_code == 200

    asyncio.run(scenario())


@pytest.mark.parametrize("token,status", [(None, 401), ("bad", 401), ("admin", 403), ("sudo", 200)])
def test_short_pilot_auth_preserves_oauth_and_sudo_checks(pool, pilot, token, status):
    api = FastAPI()

    @api.get("/rpc")
    async def rpc(operator: str = Depends(pilot.pilot_operator)):
        return {"operator": operator}

    async def scenario():
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://panel") as client:
            response = await client.get("/rpc", headers=headers)
        assert response.status_code == status
        if status == 401:
            assert response.headers["www-authenticate"] == "Bearer"

    asyncio.run(scenario())
