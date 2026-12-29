"""Пользовательский API стороннего бота и границы его bearer-токена."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import pathlib
import sys
import types
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from threading import BoundedSemaphore, Event, current_thread
from types import SimpleNamespace

import httpx
import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import sessionmaker

_share_stub = types.ModuleType("app.subscription.share")
_share_stub.generate_v2ray_links = lambda *args, **kwargs: []
sys.modules.setdefault("app.subscription.share", _share_stub)

from app import xray
from app.db import crud, get_db
from app.db.base import Base
from app.db.models import Bot, User, UserDevice
from app.models import admin as admin_models
from app.models.admin import Admin
from app.models.user import UserStatus
from app.services import bot_access
from app.xray import config as xray_config
from app.xray import operations
from xray_api import exceptions as xray_exc
from xray_api.types.account import XTLSFlows

_ROOT = pathlib.Path(__file__).parent.parent
_ROUTER_SPEC = importlib.util.spec_from_file_location(
    "bot_access_router_under_test",
    _ROOT / "app/routers/bot_access.py",
)
bot_access_router = importlib.util.module_from_spec(_ROUTER_SPEC)
assert _ROUTER_SPEC.loader is not None
_ROUTER_SPEC.loader.exec_module(bot_access_router)


TOKEN_A = "external-token-a"
TOKEN_B = "external-token-b"


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@pytest.fixture
def db(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'bot-access.sqlite3'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    bot_a = Bot(username="bot_a", api_token_hash=_token_hash(TOKEN_A))
    bot_b = Bot(username="bot_b", api_token_hash=_token_hash(TOKEN_B))
    session.add_all([bot_a, bot_b])
    session.flush()
    session.add(
        User(
            username="foreign_user",
            bot=bot_b,
            status=UserStatus.active,
            subscription_token="foreign-sub-token",
        )
    )
    session.commit()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture
def client(db, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("app.models.user.generate_v2ray_links", _share_stub.generate_v2ray_links)
    app = FastAPI()
    app.include_router(bot_access_router.router)

    @app.get("/api/user")
    @app.get("/api/hosts")
    def old_admin_route(admin: Admin = Depends(Admin.get_current)):
        return {"username": admin.username}

    app.dependency_overrides[get_db] = lambda: db
    sessions = sessionmaker(bind=db.get_bind())
    app.dependency_overrides[bot_access.mutation_session_factory] = lambda: sessions
    monkeypatch.setattr(xray, "operations", operations, raising=False)
    monkeypatch.setattr(xray, "api", ProjectionClient("master"), raising=False)
    monkeypatch.setattr(xray, "nodes", {}, raising=False)
    monkeypatch.setattr(xray, "master_inbound_tags", [], raising=False)
    monkeypatch.setattr(
        xray,
        "config",
        SimpleNamespace(
            inbounds_by_protocol={"vless": [{"tag": "default-vless"}]},
            inbounds_by_tag={"default-vless": {"tag": "default-vless"}},
        ),
        raising=False,
    )
    monkeypatch.setattr(admin_models, "get_admin_payload", lambda token: None)
    issued_tokens = iter(("first-sub-token", "second-sub-token", "third-sub-token"))
    monkeypatch.setattr(crud, "create_subscription_token", lambda username: next(issued_tokens))

    class ObservedExecutor(ThreadPoolExecutor):
        def __init__(self):
            super().__init__(max_workers=4)
            self.futures = []

        def submit(self, *args, **kwargs):
            future = super().submit(*args, **kwargs)
            self.futures.append(future)
            return future

    executor = ObservedExecutor()
    recovery_slots = BoundedSemaphore(4096)
    recovery_queue = bot_access.RecoveryQueue(recovery_slots.release, delay=1.0)
    monkeypatch.setattr(bot_access, "_recovery_slots", recovery_slots)
    monkeypatch.setattr(bot_access, "_recovery_queue", recovery_queue)

    class DeliveryAwareClient(TestClient):
        def request(self, *args, **kwargs):
            count = len(executor.futures)
            response = super().request(*args, **kwargs)
            for future in executor.futures[count:]:
                future.result(timeout=10)
            return response

    monkeypatch.setattr(bot_access, "_delivery_executor", executor)
    try:
        yield DeliveryAwareClient(app)
    finally:
        executor.shutdown(wait=True)
        recovery_queue.close()


def _auth(token: str = TOKEN_A) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _create_payload(**overrides):
    payload = {
        "username": "own_user",
        "proxies": {"vless": {"flow": "xtls-rprx-vision"}},
        "expire": 0,
        "device_limit": 0,
    }
    payload.update(overrides)
    return payload


def test_token_creates_user_for_own_bot_and_ignores_owner_and_inbounds(client, db):
    response = client.post(
        "/api/bot-access/users",
        headers=_auth(),
        json=_create_payload(
            bot_username="bot_b",
            inbounds={"vless": ["foreign-inbound"]},
        ),
    )

    assert response.status_code == 200
    assert response.json() == {
        "username": "own_user",
        "status": "active",
        "expire": None,
        "device_limit": None,
        "subscription_url": response.json()["subscription_url"],
    }
    token = db.query(User).filter_by(username="own_user").one().subscription_token
    assert response.json()["subscription_url"].endswith("/sub/" + token)
    created = db.query(User).filter_by(username="own_user").one()
    assert created.bot.username == "bot_a"
    assert created.admin is None
    assert created.data_limit is None
    assert created.inbounds.get("vless", []) != ["foreign-inbound"]


@pytest.mark.parametrize(
    ("inbound", "expected"),
    [
        ({"network": "tcp", "tls": "reality"}, XTLSFlows.VISION),
        ({"network": "tcp", "tls": "tls"}, XTLSFlows.VISION),
        ({"network": "raw", "tls": "reality"}, XTLSFlows.VISION),
        ({"network": "raw", "tls": "tls"}, XTLSFlows.VISION),
        ({"network": "raw", "tls": "none"}, XTLSFlows.NONE),
        ({"network": "raw", "tls": "reality", "header_type": "http"}, XTLSFlows.NONE),
        ({"network": "kcp", "tls": "reality"}, XTLSFlows.VISION),
        ({"network": "ws", "tls": "reality"}, XTLSFlows.NONE),
        ({"network": "tcp"}, XTLSFlows.NONE),
        ({"network": "tcp", "tls": "reality", "header_type": "http"}, XTLSFlows.NONE),
    ],
)
def test_strict_projection_keeps_vision_only_for_compatible_transport(client, db, inbound, expected):
    assert client.post("/api/bot-access/users", headers=_auth(), json=_create_payload()).status_code == 200
    xray.config.inbounds_by_tag["default-vless"] = {"tag": "default-vless", **inbound}
    user = db.query(User).filter_by(username="own_user").one()
    account = operations.user_projection(user).accounts["default-vless"]
    assert account.flow == expected


@pytest.mark.parametrize(
    ("network", "settings", "expected"),
    [
        ("raw", {}, XTLSFlows.VISION),
        ("tcp", {}, XTLSFlows.VISION),
        ("raw", {"tcpSettings": {"header": {"type": "http"}}}, XTLSFlows.NONE),
        ("tcp", {"rawSettings": {"header": {"type": "http"}}}, XTLSFlows.NONE),
        ("raw", {"rawSettings": {}, "tcpSettings": {"header": {"type": "http"}}}, XTLSFlows.VISION),
    ],
)
def test_vision_matches_startup_config(client, db, monkeypatch, network, settings, expected):
    assert client.post("/api/bot-access/users", headers=_auth(), json=_create_payload()).status_code == 200
    user = db.query(User).filter_by(username="own_user").one()
    tag = "default-vless"
    inbound = {
        "tag": tag,
        "protocol": "vless",
        "port": 443,
        "settings": {"clients": [], "decryption": "none"},
        "streamSettings": {
            "network": network,
            "security": "reality",
            "realitySettings": {"publicKey": "test", "shortIds": ["abcd"]},
            **settings,
        },
    }
    config = xray_config.XRayConfig({"inbounds": [inbound], "outbounds": [{"tag": "direct", "protocol": "freedom"}]})
    monkeypatch.setattr(xray, "config", config)
    monkeypatch.setattr(xray_config, "GetDB", sessionmaker(bind=db.get_bind()))

    clients = config.include_db_users().get_inbound(tag)["settings"]["clients"]
    account = operations.user_projection(user).accounts[tag]
    startup = next(item for item in clients if item["email"] == account.email)
    assert account.flow == expected
    assert startup.get("flow", "") == expected.value


@pytest.mark.parametrize("operation", ["add_user", "update_user", "add_user_to_node"])
def test_raw_reality_preserves_vision_on_node(client, db, operation, monkeypatch):
    assert client.post("/api/bot-access/users", headers=_auth(), json=_create_payload()).status_code == 200
    user = db.query(User).filter_by(username="own_user").one()
    tag = "default-vless"
    xray.config.inbounds_by_tag[tag] = {"tag": tag, "network": "raw", "tls": "reality"}
    node = SimpleNamespace(api=ProjectionClient("node"), started=True, inbound_tags={tag})
    xray.nodes[1] = node

    def capture(api, inbound_tag, account, *_args):
        api.add_inbound_user(tag=inbound_tag, user=account, timeout=10)

    monkeypatch.setattr(operations, "_add_user_to_inbound", capture)
    monkeypatch.setattr(operations, "_alter_inbound_user", capture)
    if operation == "add_user_to_node":
        operations.add_user_to_node(user, 1)
    else:
        getattr(operations, operation)(user)

    assert node.api.users[tag, f"{user.id}.{user.username}"].flow == XTLSFlows.VISION


def test_list_and_card_only_expose_users_of_token_bot(client, db):
    own = User(
        username="own_user",
        bot=db.query(Bot).filter_by(username="bot_a").one(),
        status=UserStatus.active,
        expire=2_000_000_000,
        device_limit=3,
        subscription_token="own-sub-token",
    )
    db.add(own)
    db.commit()

    listed = client.get("/api/bot-access/users", headers=_auth())
    own_card = client.get("/api/bot-access/users/own_user", headers=_auth())
    foreign_card = client.get("/api/bot-access/users/foreign_user", headers=_auth())

    assert listed.status_code == 200
    assert [item["username"] for item in listed.json()] == ["own_user"]
    assert own_card.status_code == 200
    assert own_card.json()["subscription_url"].endswith("/sub/own-sub-token")
    assert foreign_card.status_code == 404


def test_update_accepts_only_expire_device_limit_and_active_or_disabled_status(client, db):
    own = User(
        username="own_user",
        bot=db.query(Bot).filter_by(username="bot_a").one(),
        status=UserStatus.active,
        subscription_token="own-sub-token",
    )
    db.add(own)
    db.commit()

    updated = client.put(
        "/api/bot-access/users/own_user",
        headers=_auth(),
        json={"expire": 2_000_000_000, "device_limit": 4, "status": "disabled"},
    )

    assert updated.status_code == 200
    assert updated.json() | {"subscription_url": ""} == {
        "username": "own_user",
        "status": "disabled",
        "expire": 2_000_000_000,
        "device_limit": 4,
        "subscription_url": "",
    }
    assert xray.api.users == {}
    assert (
        client.put(
            "/api/bot-access/users/own_user",
            headers=_auth(),
            json={"status": "on_hold"},
        ).status_code
        == 422
    )
    assert (
        client.put(
            "/api/bot-access/users/own_user",
            headers=_auth(),
            json={"data_limit": 100},
        ).status_code
        == 422
    )
    assert (
        client.put(
            "/api/bot-access/users/foreign_user",
            headers=_auth(),
            json={"status": "disabled"},
        ).status_code
        == 404
    )


def test_update_removes_user_when_expire_changes_status(client):
    created = client.post("/api/bot-access/users", headers=_auth(), json=_create_payload())
    assert created.status_code == 200

    response = client.put(
        "/api/bot-access/users/own_user",
        headers=_auth(),
        json={"expire": 1},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "expired"
    assert xray.api.users == {}


@pytest.mark.parametrize(
    "proxies",
    [
        {"trojan": {}},
        {"vless": {"flow": ""}},
        {"vless": {"flow": "xtls-rprx-vision"}, "vmess": {}},
    ],
)
def test_create_rejects_any_proxy_contract_except_vision_vless(client, proxies):
    response = client.post(
        "/api/bot-access/users",
        headers=_auth(),
        json=_create_payload(proxies=proxies),
    )

    assert response.status_code == 422


@pytest.mark.parametrize("path", ["create", "modify"])
def test_device_limit_rejects_values_outside_mysql_integer_range(client, path):
    if path == "create":
        response = client.post(
            "/api/bot-access/users",
            headers=_auth(),
            json=_create_payload(device_limit=2_147_483_648),
        )
    else:
        assert client.post("/api/bot-access/users", headers=_auth(), json=_create_payload()).status_code == 200
        response = client.put(
            "/api/bot-access/users/own_user",
            headers=_auth(),
            json={"device_limit": 2_147_483_648},
        )

    assert response.status_code == 422


def test_duplicate_username_returns_conflict(client):
    assert client.post("/api/bot-access/users", headers=_auth(), json=_create_payload()).status_code == 200
    assert client.post("/api/bot-access/users", headers=_auth(), json=_create_payload()).status_code == 409


def test_create_succeeds_when_configured_node_is_not_ready(client, db, monkeypatch):
    monkeypatch.setattr(xray, "nodes", {7: SimpleNamespace(_started=False, _session_id=None, inbound_tags=[])})
    bot = db.query(Bot).filter_by(username="bot_a").one()
    user = bot_access.create_user(db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    assert user.username == "own_user"
    assert db.query(User).filter_by(username="own_user").one().bot.username == "bot_a"


def test_created_user_background_projection_loads_current_user(client, db, monkeypatch):
    bot = db.query(Bot).filter_by(username="bot_a").one()
    bot_id = bot.id
    user = bot_access.create_user(db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    user_id = user.id
    projected = []
    monkeypatch.setattr(
        operations.StrictUserProjection, "apply_available", lambda projection, **_: projected.append(projection.user_id)
    )
    bot_access.project_user_access(bot_id, user_id, lambda: nullcontext(db))
    assert projected == [user_id]


def test_create_api_succeeds_when_node_offline(client, db, monkeypatch):
    monkeypatch.setattr(xray, "nodes", {7: SimpleNamespace(_started=False, _session_id=None, inbound_tags=[])})
    projected = Event()
    monkeypatch.setattr(operations.StrictUserProjection, "apply_available", lambda _, **kwargs: projected.set())

    async def request():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app), base_url="http://test") as http:
            return await http.post("/api/bot-access/users", headers=_auth(), json=_create_payload())

    response = asyncio.run(request())
    assert response.status_code == 200
    assert response.json()["username"] == "own_user"
    assert projected.wait(5)


@pytest.mark.parametrize("mutation", ["update", "disable", "revoke"])
def test_mutations_succeed_when_node_is_offline(client, db, monkeypatch, mutation):
    bot = db.query(Bot).filter_by(username="bot_a").one()
    user = bot_access.create_user(db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    monkeypatch.setattr(xray, "nodes", {7: SimpleNamespace(_started=False, _session_id=None, inbound_tags=[])})
    if mutation == "revoke":
        result = bot_access.revoke_user_sub(db, user)
        assert result.subscription_token == "second-sub-token"
    else:
        payload = {"status": "disabled"} if mutation == "disable" else {"device_limit": 3}
        result = bot_access.update_user(db, user, bot_access.BotAccessUserModify.model_validate(payload))
        assert result.status == UserStatus.disabled if mutation == "disable" else result.device_limit == 3


@pytest.mark.parametrize("later", ["disable", "revoke"])
def test_delivery_reloads_latest_state_and_serializes_actual_rpc(client, monkeypatch, tmp_path, later):
    engine = create_engine(f"sqlite:///{tmp_path / 'delivery.sqlite3'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    with sessions() as session:
        bot = Bot(username="delivery_bot")
        session.add(bot)
        session.commit()
        user = bot_access.create_user(session, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
        bot_id, user_id = user.bot_id, user.id

    started, release, second_started, second_rpc = Event(), Event(), Event(), Event()
    snapshots = []

    def apply(projection, **_kwargs):
        if not started.is_set():
            started.set()
            assert release.wait(5)
        else:
            second_rpc.set()
        account = projection.current.accounts.get("default-vless")
        snapshots.append(str(account.id) if account else None)

    def deliver_second():
        second_started.set()
        bot_access.project_user_access(bot_id, user_id, sessions)

    monkeypatch.setattr(operations.StrictUserProjection, "apply_available", apply)
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(bot_access.project_user_access, bot_id, user_id, sessions)
            assert started.wait(5)
            with sessions() as session:
                user = session.get(User, user_id)
                if later == "disable":
                    bot_access.update_user(session, user, bot_access.BotAccessUserModify(status="disabled"))
                else:
                    bot_access.revoke_user_sub(session, user)
            second = executor.submit(deliver_second)
            assert second_started.wait(5)
            assert not second_rpc.wait(0.2)
            release.set()
            first.result(timeout=5)
            second.result(timeout=5)
        assert len(snapshots) == 3
        if later == "disable":
            assert snapshots[0] is not None and snapshots[1:] == [None, None]
        else:
            assert snapshots[0] != snapshots[1] == snapshots[2]
    finally:
        release.set()
        engine.dispose()


def test_available_projection_updates_ready_nodes_and_skips_offline(client, db, monkeypatch):
    bot = db.query(Bot).filter_by(username="bot_a").one()
    user = bot_access.create_user(db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    master, ready, offline = (ProjectionClient(name) for name in ("master", "ready", "offline"))
    monkeypatch.setattr(xray, "api", master)
    monkeypatch.setattr(
        xray,
        "nodes",
        {
            1: SimpleNamespace(api=ready, _started=True, _session_id="session", inbound_tags=[]),
            2: SimpleNamespace(api=offline, _started=False, _session_id=None, inbound_tags=[]),
        },
    )
    operations.StrictUserProjection(user, previous=None).apply_available()
    assert len(master.users) == len(ready.users) == 1
    assert offline.events == []


def test_available_projection_removes_access_on_user_blocked_node(client, db, monkeypatch):
    bot = db.query(Bot).filter_by(username="bot_a").one()
    user = bot_access.create_user(db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    ready = ProjectionClient("blocked")
    monkeypatch.setattr(
        xray,
        "nodes",
        {
            7: SimpleNamespace(api=ready, _started=True, _session_id="session", inbound_tags=[]),
        },
    )
    projection = operations.StrictUserProjection(user, previous=None)
    account = projection.current.accounts["default-vless"]
    ready.users[("default-vless", account.email)] = account
    projection.apply_available(blocked_node_ids={7})
    assert ready.users == {}


def test_delivery_uses_node_blocks_from_database(client, db, monkeypatch):
    from app.db.models import Node, NodeUserBlock

    bot = db.query(Bot).filter_by(username="bot_a").one()
    user = bot_access.create_user(db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    node = Node(id=7, name="blocked", address="127.0.0.1", port=62050, api_port=62051)
    db.add(node)
    db.add(NodeUserBlock(node_id=7, user_id=user.id, period="month"))
    db.commit()
    bot_id, user_id = user.bot_id, user.id
    blocked, healthy = ProjectionClient("blocked"), ProjectionClient("healthy")
    account = operations.user_projection(user).accounts["default-vless"]
    blocked.users[("default-vless", account.email)] = account
    monkeypatch.setattr(
        xray,
        "nodes",
        {
            7: SimpleNamespace(api=blocked, _started=True, _session_id="ready", inbound_tags=[]),
            8: SimpleNamespace(api=healthy, _started=True, _session_id="ready", inbound_tags=[]),
        },
    )
    bot_access.project_user_access(bot_id, user_id, lambda: nullcontext(db))
    assert blocked.users == {}
    assert len(healthy.users) == 1


def test_available_projection_continues_after_node_failure_without_logging_secrets(client, db, monkeypatch, caplog):
    bot = db.query(Bot).filter_by(username="bot_a").one()
    user = bot_access.create_user(db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    failed, ready = ProjectionClient("failed"), ProjectionClient("ready")
    secret = "secret-do-not-log"

    def fail(**_kwargs):
        raise RuntimeError(secret)

    monkeypatch.setattr(failed, "remove_inbound_user", fail)
    monkeypatch.setattr(
        xray,
        "nodes",
        {
            1: SimpleNamespace(api=failed, _started=True, _session_id="ready", inbound_tags=[]),
            2: SimpleNamespace(api=ready, _started=True, _session_id="ready", inbound_tags=[]),
        },
    )
    operations.StrictUserProjection(user, previous=None).apply_available()
    assert len(ready.users) == 1
    assert "node=1" in caplog.text and "RuntimeError" in caplog.text
    assert secret not in caplog.text


def test_available_projection_respects_master_inbound_tags(client, db, monkeypatch):
    bot = db.query(Bot).filter_by(username="bot_a").one()
    user = bot_access.create_user(db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    master = ProjectionClient("master")
    monkeypatch.setattr(xray, "api", master)
    monkeypatch.setattr(xray, "master_inbound_tags", ["another-tag"])
    operations.StrictUserProjection(user, previous=None).apply_available()
    assert master.events == []


@pytest.mark.parametrize("transition", ["expired", "deleted"])
def test_delivery_does_not_restore_access_after_expiry_from_other_path(client, monkeypatch, tmp_path, transition):
    engine = create_engine(f"sqlite:///{tmp_path / 'expiry.sqlite3'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    with sessions() as session:
        bot = Bot(username="expiry_bot")
        session.add(bot)
        session.commit()
        user = bot_access.create_user(session, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
        bot_id, user_id = user.bot_id, user.id
    started, release = Event(), Event()
    remote = {"active": False}

    def apply(projection, **_kwargs):
        started.set()
        assert release.wait(5)
        remote["active"] = bool(projection.current.accounts)

    monkeypatch.setattr(operations.StrictUserProjection, "apply_available", apply)
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            delivery = executor.submit(bot_access.project_user_access, bot_id, user_id, sessions)
            assert started.wait(5)
            with sessions() as session:
                current = session.get(User, user_id)
                if transition == "deleted":
                    session.delete(current)
                else:
                    current.status = UserStatus.expired
                session.commit()
            remote["active"] = False
            release.set()
            delivery.result(timeout=5)
        assert remote["active"] is False
    finally:
        release.set()
        engine.dispose()


@pytest.mark.parametrize("transition", ["unchanged", "disabled", "rotated"])
def test_delivery_does_not_remove_user_moved_to_another_bot(client, monkeypatch, tmp_path, transition):
    engine = create_engine(f"sqlite:///{tmp_path / 'ownership.sqlite3'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    with sessions() as session:
        first_bot, second_bot = Bot(username="first_bot"), Bot(username="second_bot")
        session.add_all([first_bot, second_bot])
        session.commit()
        user = bot_access.create_user(
            session, first_bot, bot_access.BotAccessUserCreate.model_validate(_create_payload())
        )
        old_bot_id, new_bot_id, user_id = first_bot.id, second_bot.id, user.id
    started, release = Event(), Event()
    snapshots = []

    def apply(projection, **_kwargs):
        started.set()
        assert release.wait(5)
        account = projection.current.accounts.get("default-vless")
        snapshots.append(str(account.id) if account else None)

    monkeypatch.setattr(operations.StrictUserProjection, "apply_available", apply)
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            delivery = executor.submit(bot_access.project_user_access, old_bot_id, user_id, sessions)
            assert started.wait(5)
            with sessions() as session:
                moved = session.get(User, user_id)
                moved.bot_id = new_bot_id
                if transition == "disabled":
                    moved.status = UserStatus.disabled
                elif transition == "rotated":
                    moved.proxies[0].settings = {
                        **moved.proxies[0].settings,
                        "id": "00000000-0000-0000-0000-000000000001",
                    }
                session.commit()
            release.set()
            delivery.result(timeout=5)
        if transition == "unchanged":
            assert len(snapshots) == 1 and snapshots[0] is not None
        elif transition == "disabled":
            assert len(snapshots) == 2 and snapshots[0] is not None and snapshots[1] is None
        else:
            assert len(snapshots) == 2 and snapshots[0] != snapshots[1] == "00000000-0000-0000-0000-000000000001"
    finally:
        release.set()
        engine.dispose()


def test_delivery_skips_user_already_moved_to_another_bot(client, db, monkeypatch):
    first_bot = db.query(Bot).filter_by(username="bot_a").one()
    second_bot = db.query(Bot).filter_by(username="bot_b").one()
    user = bot_access.create_user(db, first_bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    first_bot_id, user_id = first_bot.id, user.id
    user.bot_id = second_bot.id
    db.commit()
    calls = []
    monkeypatch.setattr(operations.StrictUserProjection, "apply_available", lambda *_args, **_kwargs: calls.append(1))
    bot_access.project_user_access(first_bot_id, user_id, lambda: nullcontext(db))
    assert calls == []


def test_response_does_not_expose_user_transferred_after_commit(client, monkeypatch, tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'response-owner.sqlite3'}", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    with sessions() as session:
        first, second = Bot(username="first_owner"), Bot(username="second_owner")
        session.add_all([first, second])
        session.commit()
        user = bot_access.create_user(session, first, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
        first_id, second_id, user_id = first.id, second.id, user.id
    original_commit = bot_access._commit_user

    def transfer_after_commit(session, user):
        original_commit(session, user)
        with sessions() as other:
            moved = other.get(User, user_id)
            moved.bot_id = second_id
            moved.subscription_token = "new-owner-private-token"
            other.commit()

    monkeypatch.setattr(bot_access, "_commit_user", transfer_after_commit)
    monkeypatch.setattr(bot_access, "project_user_access", lambda *_args: None)
    try:
        with pytest.raises(HTTPException) as error:
            asyncio.run(
                bot_access.run_mutation(
                    first_id,
                    "update",
                    session_factory=sessions,
                    username="own_user",
                    payload=bot_access.BotAccessUserModify(device_limit=3),
                )
            )
        assert error.value.status_code == 404
    finally:
        engine.dispose()


def test_delivery_does_not_loop_for_proxy_settings_without_id(client, db, monkeypatch):
    bot = db.query(Bot).filter_by(username="bot_a").one()
    user = bot_access.create_user(db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    user.proxies[0].settings = {"flow": "xtls-rprx-vision"}
    db.commit()
    bot_id, user_id = user.bot_id, user.id
    applied = []
    monkeypatch.setattr(operations.StrictUserProjection, "apply_available", lambda *_args, **_kwargs: applied.append(1))
    bot_access.project_user_access(bot_id, user_id, lambda: nullcontext(db))
    assert applied == [1]


def test_delivery_limits_repeated_changes_and_logs_error(client, db, monkeypatch, caplog):
    bot = db.query(Bot).filter_by(username="bot_a").one()
    user = bot_access.create_user(db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    bot_id, user_id = user.bot_id, user.id
    applied = []

    def apply(_projection, **_kwargs):
        applied.append(1)
        assert len(applied) <= 3
        current = db.get(User, user_id)
        current.proxies[0].settings = {
            "flow": "xtls-rprx-vision",
            "id": f"00000000-0000-0000-0000-{len(applied):012d}",
        }
        db.commit()

    monkeypatch.setattr(operations.StrictUserProjection, "apply_available", apply)
    with pytest.raises(bot_access._DeliveryStateUnstable):
        bot_access.project_user_access(bot_id, user_id, lambda: nullcontext(db))
    assert len(applied) == 3
    assert "state_changed_repeatedly" in caplog.text


def test_http_mutations_apply_to_ready_node_when_another_is_offline(client, monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'http_delivery.sqlite3'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    with sessions() as session:
        session.add(Bot(username="http_bot", api_token_hash=_token_hash(TOKEN_A)))
        session.commit()
    ready, offline = ProjectionClient("ready"), ProjectionClient("offline")
    monkeypatch.setattr(
        xray,
        "nodes",
        {
            1: SimpleNamespace(api=ready, _started=True, _session_id="ready", inbound_tags=[]),
            2: SimpleNamespace(api=offline, _started=False, _session_id=None, inbound_tags=[]),
        },
    )
    app = FastAPI()
    app.include_router(bot_access_router.router)
    app.dependency_overrides[bot_access.mutation_session_factory] = lambda: sessions

    class ObservedExecutor(ThreadPoolExecutor):
        def __init__(self):
            super().__init__(max_workers=2)
            self.futures = []

        def submit(self, *args, **kwargs):
            future = super().submit(*args, **kwargs)
            self.futures.append(future)
            return future

    def request(http, method, path, body=None):
        previous_count = len(delivery_executor.futures)
        response = http.request(method, path, headers=_auth(), json=body)
        assert response.status_code == 200
        assert len(delivery_executor.futures) == previous_count + 1
        delivery_executor.futures[-1].result(timeout=5)
        return response

    try:
        with ObservedExecutor() as delivery_executor:
            monkeypatch.setattr(bot_access, "_delivery_executor", delivery_executor)
            with TestClient(app) as http:
                created = request(http, "POST", "/api/bot-access/users", _create_payload())
                assert len(ready.users) == 1
                result = request(http, "PUT", "/api/bot-access/users/own_user", {"device_limit": 3})
                assert result.json()["device_limit"] == 3
                request(http, "PUT", "/api/bot-access/users/own_user", {"status": "disabled"})
                assert ready.users == {}
                request(http, "PUT", "/api/bot-access/users/own_user", {"status": "active"})
                old_key = str(next(iter(ready.users.values())).id)
                revoked = request(http, "POST", "/api/bot-access/users/own_user/revoke_sub")
                assert str(next(iter(ready.users.values())).id) != old_key
                assert revoked.json()["subscription_url"] != created.json()["subscription_url"]
                with sessions() as session:
                    persisted = session.query(User).filter_by(username="own_user").one()
                    assert str(next(iter(ready.users.values())).id) == persisted.proxies[0].settings["id"]
                assert offline.events == []
    finally:
        engine.dispose()


def test_http_response_does_not_wait_for_slow_ready_node(client, monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'slow-node.sqlite3'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    with sessions() as session:
        session.add(Bot(username="slow_bot", api_token_hash=_token_hash(TOKEN_A)))
        session.commit()
    started, release = Event(), Event()

    def slow_rpc(_projection, **_kwargs):
        started.set()
        assert release.wait(5)

    monkeypatch.setattr(operations.StrictUserProjection, "apply_available", slow_rpc)
    app = FastAPI()
    app.include_router(bot_access_router.router)
    app.dependency_overrides[bot_access.mutation_session_factory] = lambda: sessions

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
            response = await asyncio.wait_for(
                http.post("/api/bot-access/users", headers=_auth(), json=_create_payload()),
                timeout=3,
            )
            assert response.status_code == 200
            assert await asyncio.to_thread(started.wait, 3)
            assert not release.is_set()
            with sessions() as session:
                assert session.query(User).filter_by(username="own_user").first() is not None

    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            monkeypatch.setattr(bot_access, "_delivery_executor", executor)
            try:
                asyncio.run(scenario())
            finally:
                release.set()
    finally:
        engine.dispose()


def test_cancelled_http_waiter_does_not_lose_committed_delivery(client, db, monkeypatch):
    bot_id = db.query(Bot).filter_by(username="bot_a").one().id
    started, release, delivered = Event(), Event(), Event()
    real_create = bot_access.create_user

    def blocked_create(*args):
        started.set()
        assert release.wait(5)
        return real_create(*args)

    monkeypatch.setattr(bot_access, "create_user", blocked_create)
    monkeypatch.setattr(bot_access, "project_user_access", lambda *_args: delivered.set())

    async def scenario():
        task = asyncio.create_task(
            bot_access.run_mutation(
                bot_id,
                "create",
                session_factory=lambda: nullcontext(db),
                payload=bot_access.BotAccessUserCreate.model_validate(_create_payload()),
            )
        )
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        assert await asyncio.to_thread(delivered.wait, 5)

    try:
        asyncio.run(scenario())
    finally:
        release.set()
    assert db.query(User).filter_by(username="own_user").one()


def test_delivery_submission_failure_happens_before_database_change(client, db, monkeypatch):
    bot_id = db.query(Bot).filter_by(username="bot_a").one().id

    def reject(*_args, **_kwargs):
        raise RuntimeError("executor is shut down")

    monkeypatch.setattr(bot_access._delivery_executor, "submit", reject)
    with pytest.raises(HTTPException) as error:
        asyncio.run(
            bot_access.run_mutation(
                bot_id,
                "create",
                session_factory=lambda: nullcontext(db),
                payload=bot_access.BotAccessUserCreate.model_validate(_create_payload()),
            )
        )
    assert error.value.status_code == 503
    assert db.query(User).filter_by(username="own_user").first() is None


def test_full_delivery_queue_rejects_before_database_change(client, db, monkeypatch):
    from threading import BoundedSemaphore

    bot_id = db.query(Bot).filter_by(username="bot_a").one().id
    slots = BoundedSemaphore(1)
    assert slots.acquire(blocking=False)
    monkeypatch.setattr(bot_access, "_delivery_slots", slots)
    try:
        with pytest.raises(HTTPException) as error:
            asyncio.run(
                bot_access.run_mutation(
                    bot_id,
                    "create",
                    session_factory=lambda: nullcontext(db),
                    payload=bot_access.BotAccessUserCreate.model_validate(_create_payload()),
                )
            )
        assert error.value.status_code == 503
        assert db.query(User).filter_by(username="own_user").first() is None
    finally:
        slots.release()


@pytest.mark.parametrize("outcome", ["not_committed", "committed"])
@pytest.mark.parametrize("operation", ["create", "update", "revoke"])
def test_uncertain_commit_reports_503_and_requests_reconciliation(client, db, monkeypatch, outcome, operation):
    bot = db.query(Bot).filter_by(username="bot_a").one()
    bot_id = bot.id
    original_token = None
    if operation != "create":
        user = bot_access.create_user(db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
        original_token = user.subscription_token
    delivered = Event()
    monkeypatch.setattr(bot_access, "project_user_access", lambda *_args: delivered.set())

    def fail(_session):
        raise RuntimeError("database-secret-canary")

    event_name = "before_commit" if outcome == "not_committed" else "after_commit"
    event.listen(db, event_name, fail)
    try:
        with pytest.raises(HTTPException) as error:
            payload = (
                bot_access.BotAccessUserCreate.model_validate(_create_payload())
                if operation == "create"
                else bot_access.BotAccessUserModify(device_limit=3)
                if operation == "update"
                else None
            )
            asyncio.run(
                bot_access.run_mutation(
                    bot_id,
                    operation,
                    session_factory=lambda: nullcontext(db),
                    username="own_user",
                    payload=payload,
                )
            )
        assert error.value.status_code == 503
        assert error.value.detail == "Unable to confirm user access"
        assert delivered.wait(5)
    finally:
        event.remove(db, event_name, fail)
    user = db.query(User).filter_by(username="own_user").first()
    if operation == "create":
        assert (user is not None) == (outcome == "committed")
    elif operation == "update":
        assert user.device_limit == (3 if outcome == "committed" else None)
    else:
        assert (user.subscription_token != original_token) == (outcome == "committed")


@pytest.mark.parametrize("outcome", ["not_committed", "committed"])
def test_uncertain_create_reconciles_using_fresh_session(client, monkeypatch, tmp_path, outcome):
    engine = create_engine(f"sqlite:///{tmp_path / 'uncertain.sqlite3'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    with sessions() as session:
        bot = Bot(username="uncertain_bot")
        session.add(bot)
        session.commit()
        bot_id = bot.id
    ready = ProjectionClient("ready")
    monkeypatch.setattr(
        xray,
        "nodes",
        {
            7: SimpleNamespace(api=ready, _started=True, _session_id="ready", inbound_tags=[]),
        },
    )

    def fail(_session):
        raise RuntimeError("commit-canary")

    @contextmanager
    def session_factory():
        with sessions() as session:
            event.listen(session, "before_commit" if outcome == "not_committed" else "after_commit", fail)
            yield session

    class ObservedExecutor(ThreadPoolExecutor):
        def __init__(self):
            super().__init__(max_workers=1)
            self.futures = []

        def submit(self, *args, **kwargs):
            result = super().submit(*args, **kwargs)
            self.futures.append(result)
            return result

    try:
        with ObservedExecutor() as executor:
            monkeypatch.setattr(bot_access, "_delivery_executor", executor)
            with pytest.raises(HTTPException) as error:
                asyncio.run(
                    bot_access.run_mutation(
                        bot_id,
                        "create",
                        session_factory=session_factory,
                        payload=bot_access.BotAccessUserCreate.model_validate(_create_payload()),
                    )
                )
            assert error.value.status_code == 503
            assert len(executor.futures) == 1
            executor.futures[0].result(timeout=5)
        with sessions() as session:
            user = session.query(User).filter_by(username="own_user").first()
            assert (user is not None) == (outcome == "committed")
            assert bool(ready.users) == (outcome == "committed")
            if user is not None:
                assert str(next(iter(ready.users.values())).id) == user.proxies[0].settings["id"]
    finally:
        engine.dispose()


def test_revoke_subscription_is_scoped_and_changes_link(client, db):
    created = client.post("/api/bot-access/users", headers=_auth(), json=_create_payload())
    old_url = created.json()["subscription_url"]

    response = client.post("/api/bot-access/users/own_user/revoke_sub", headers=_auth())

    assert response.status_code == 200
    assert response.json()["subscription_url"] != old_url
    assert client.post("/api/bot-access/users/foreign_user/revoke_sub", headers=_auth()).status_code == 404


def test_create_does_not_depend_on_configured_node_query(client, db, monkeypatch):
    compensated = []

    def unavailable_nodes(*args, **kwargs):
        raise RuntimeError("node query failed")

    monkeypatch.setattr(crud, "get_nodes", unavailable_nodes)
    monkeypatch.setattr(operations.StrictUserProjection, "compensate", lambda self: compensated.append(self))

    response = client.post("/api/bot-access/users", headers=_auth(), json=_create_payload())

    assert response.status_code == 200
    assert compensated == []
    assert db.query(User).filter_by(username="own_user").one().bot.username == "bot_a"


def test_revoke_subscription_does_not_update_disabled_user_in_xray(client):
    created = client.post("/api/bot-access/users", headers=_auth(), json=_create_payload())
    assert created.status_code == 200
    disabled = client.put(
        "/api/bot-access/users/own_user",
        headers=_auth(),
        json={"status": "disabled"},
    )
    assert disabled.status_code == 200

    response = client.post("/api/bot-access/users/own_user/revoke_sub", headers=_auth())

    assert response.status_code == 200
    assert response.json()["subscription_url"].endswith("/sub/second-sub-token")
    assert xray.api.users == {}


def test_create_rejects_disabled_vless_protocol_without_creating_user(client, db):
    xray.config.inbounds_by_protocol["vless"] = []

    response = client.post("/api/bot-access/users", headers=_auth(), json=_create_payload())

    assert response.status_code == 400
    assert response.json() == {"detail": "Protocol vless is disabled on your server"}
    assert db.query(User).filter_by(username="own_user").first() is None


@pytest.mark.parametrize("token", ["unknown-token", ""])
def test_unknown_or_empty_token_is_unauthorized(client, token):
    headers = _auth(token) if token else {"Authorization": "Bearer "}
    assert client.get("/api/bot-access/users", headers=headers).status_code == 401


def test_admin_jwt_is_unauthorized_on_bot_access(client):
    assert client.get("/api/bot-access/users", headers=_auth("admin.jwt.value")).status_code == 401


@pytest.mark.parametrize("path", ["/api/user", "/api/hosts"])
def test_bot_token_does_not_authorize_old_admin_routes(client, path):
    assert client.get(path, headers=_auth()).status_code == 401


class ProjectionClient:
    """Controlled external boundary; routes, CRUD and projection run unchanged."""

    def __init__(self, name, events=None):
        self.name = name
        self.users = {}
        self.fail_add = False
        self.fail_remove = False
        self.events = events if events is not None else []

    def add_inbound_user(self, *, tag, user, timeout):
        self.events.append((self.name, "add", tag))
        if self.fail_add:
            self.fail_add -= 1
            raise xray_exc.ConnectionError("injected add failure")
        self.users[(tag, user.email)] = user.model_copy(deep=True)

    def remove_inbound_user(self, *, tag, email, timeout):
        self.events.append((self.name, "remove", tag))
        if self.fail_remove:
            self.fail_remove = False
            raise xray_exc.ConnectionError("injected remove failure")
        if self.users.pop((tag, email), None) is None:
            raise xray_exc.EmailNotFoundError("absent", email)


@pytest.fixture
def projection_cluster(client, db, monkeypatch):
    events = []
    master = ProjectionClient("master", events)
    ready = ProjectionClient("ready", events)
    offline = ProjectionClient("offline", events)
    excluded = ProjectionClient("excluded", events)
    monkeypatch.setattr(xray, "api", master)
    monkeypatch.setattr(
        xray,
        "nodes",
        {
            7: SimpleNamespace(api=ready, _started=True, _session_id="ready-session", inbound_tags=[]),
            8: SimpleNamespace(api=offline, _started=False, _session_id=None, inbound_tags=["other"]),
            9: SimpleNamespace(api=excluded, _started=True, _session_id="excluded-session", inbound_tags=["other"]),
        },
    )

    def committed(_session):
        events.append(("db", "commit", None))

    def rolled_back(_session):
        events.append(("db", "rollback", None))

    event.listen(db, "after_commit", committed)
    event.listen(db, "after_rollback", rolled_back)
    yield master, ready, offline, excluded, events
    event.remove(db, "after_commit", committed)
    event.remove(db, "after_rollback", rolled_back)


@pytest.mark.parametrize("failed_endpoint", ["master", "ready"])
@pytest.mark.parametrize("mutation", ["create", "update", "disable", "revoke"])
def test_projection_failure_preserves_mutation_and_updates_other_nodes(
    client, db, projection_cluster, mutation, failed_endpoint, caplog
):
    master, ready, offline, excluded, events = projection_cluster
    old_token = None
    if mutation != "create":
        created = client.post("/api/bot-access/users", headers=_auth(), json=_create_payload())
        assert created.status_code == 200
        old_token = created.json()["subscription_url"]
        own = db.query(User).filter_by(username="own_user").one()
        db.add(UserDevice(user_id=own.id, hwid="device", status="active"))
        db.commit()
    events.clear()
    failed = master if failed_endpoint == "master" else ready
    if mutation == "disable":
        failed.fail_remove = True
        response = client.put("/api/bot-access/users/own_user", headers=_auth(), json={"status": "disabled"})
    elif mutation == "update":
        failed.fail_add = True
        response = client.put(
            "/api/bot-access/users/own_user", headers=_auth(), json={"expire": 2_000_000_000, "device_limit": 4}
        )
    else:
        failed.fail_add = True
        response = client.post(
            "/api/bot-access/users" if mutation == "create" else "/api/bot-access/users/own_user/revoke_sub",
            headers=_auth(),
            **({"json": _create_payload()} if mutation == "create" else {}),
        )
    assert response.status_code == 200
    db.expire_all()
    own = db.query(User).filter_by(username="own_user").one()
    healthy = ready if failed_endpoint == "master" else master
    if mutation == "disable":
        assert own.status == UserStatus.disabled
        assert healthy.users == {}
    else:
        assert own.status == UserStatus.active
        assert len(healthy.users) == 1
    if mutation == "update":
        assert own.expire == 2_000_000_000 and own.device_limit == 4
    if mutation == "revoke":
        assert response.json()["subscription_url"] != old_token
    if mutation != "create":
        expected_status = "revoked" if mutation == "revoke" else "disabled" if mutation == "disable" else "active"
        assert db.query(UserDevice).filter_by(user_id=own.id).one().status == expected_status
    assert offline.users == excluded.users == {}
    assert "[bot_access.projection] failed" in caplog.text


@pytest.mark.parametrize("mutation", ["create", "update", "revoke"])
def test_projection_starts_after_commit_and_updates_ready_nodes(client, db, projection_cluster, monkeypatch, mutation):
    master, ready, offline, excluded, events = projection_cluster
    if mutation != "create":
        assert client.post("/api/bot-access/users", headers=_auth(), json=_create_payload()).status_code == 200
    events.clear()
    original_commit = bot_access._commit_user

    def observed_commit(session, user):
        original_commit(session, user)
        events.append(("db", "commit", None))

    monkeypatch.setattr(bot_access, "_commit_user", observed_commit)
    if mutation == "create":
        response = client.post("/api/bot-access/users", headers=_auth(), json=_create_payload())
    elif mutation == "update":
        response = client.put("/api/bot-access/users/own_user", headers=_auth(), json={"device_limit": 4})
    else:
        response = client.post("/api/bot-access/users/own_user/revoke_sub", headers=_auth())
    assert response.status_code == 200
    assert len(master.users) == len(ready.users) == 1
    assert master.users == ready.users
    assert offline.users == excluded.users == {}
    assert events[0] == ("db", "commit", None)
    assert ("master", "add", "default-vless") in events[1:]
    assert ("ready", "add", "default-vless") in events[1:]
    db.expire_all()
    own = db.query(User).filter_by(username="own_user").one()
    assert str(next(iter(master.users.values())).id) == own.proxies[0].settings["id"]


def test_failed_delivery_logs_and_continues_other_endpoints(client, db, projection_cluster, caplog):
    master, ready, _, _, events = projection_cluster
    assert client.post("/api/bot-access/users", headers=_auth(), json=_create_payload()).status_code == 200
    old_settings = dict(db.query(User).filter_by(username="own_user").one().proxies[0].settings)
    ready.fail_add = 1
    events.clear()
    response = client.post("/api/bot-access/users/own_user/revoke_sub", headers=_auth())
    assert response.status_code == 200
    assert len(master.users) == 1
    assert ready.users == {}
    db.expire_all()
    assert db.query(User).filter_by(username="own_user").one().proxies[0].settings != old_settings
    assert "[bot_access.projection] failed" in caplog.text and "node=7" in caplog.text


def test_legacy_threaded_helpers_still_swallow_xray_errors(client, monkeypatch):
    monkeypatch.setattr(xray, "exc", xray_exc, raising=False)
    api = ProjectionClient("legacy")
    api.fail_remove = True
    assert operations._remove_user_from_inbound(api, "default-vless", "1.user").result(timeout=2) is None
    api.fail_add = True
    account = operations.ProxyTypes("vless").account_model(email="1.user", id="00000000-0000-0000-0000-000000000001")
    assert operations._add_user_to_inbound(api, "default-vless", account).result(timeout=2) is None


def test_master_respects_its_enabled_inbound_tags(client, projection_cluster, monkeypatch):
    master, ready, _, _, events = projection_cluster
    monkeypatch.setattr(xray, "master_inbound_tags", ["other"])
    response = client.post("/api/bot-access/users", headers=_auth(), json=_create_payload())
    assert response.status_code == 200
    assert master.users == {}
    assert len(ready.users) == 1
    assert ("ready", "add", "default-vless") in events


def test_mutation_refreshes_a_user_loaded_before_previous_success(client, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'stale.sqlite3'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    try:
        with sessions() as seed:
            bot = Bot(username="stale_bot")
            seed.add(bot)
            seed.commit()
            bot_access.create_user(seed, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
        with sessions() as stale_session, sessions() as latest_session:
            stale = stale_session.query(User).filter_by(username="own_user").one()
            stale_id = stale.proxies[0].settings["id"]
            latest = latest_session.query(User).filter_by(username="own_user").one()
            latest = bot_access.revoke_user_sub(latest_session, latest)
            latest_id = latest.proxies[0].settings["id"]
            assert latest_id != stale_id
            updated = bot_access.update_user(stale_session, stale, bot_access.BotAccessUserModify(device_limit=4))
            assert updated.device_limit == 4
        with sessions() as check:
            assert check.query(User).filter_by(username="own_user").one().proxies[0].settings["id"] == latest_id
    finally:
        engine.dispose()


def test_mutation_guard_does_not_use_another_connection_or_advisory_sql():
    events = []

    def extra_connection():
        pytest.fail("mutation guard must not check out another pooled connection")

    engine = SimpleNamespace(dialect=SimpleNamespace(name="mysql"), connect=extra_connection)
    engine.engine = engine
    db = SimpleNamespace(get_bind=lambda: engine, rollback=lambda: events.append("rollback"))
    with bot_access._user_mutation_guard(db, 1, "own_user"):
        events.append("mutation")
        assert len(bot_access._mutation_locks) == 1
    assert events[-1] == "mutation"
    assert all(step == "rollback" for step in events[:-1])
    assert not bot_access._mutation_locks


@pytest.mark.parametrize("mutation", ["update", "revoke"])
def test_existing_user_is_reloaded_with_row_lock_before_mutation(client, db, monkeypatch, mutation):
    bot = db.query(Bot).filter_by(username="bot_a").one()
    user = bot_access.create_user(db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    order = []
    name = "update_user" if mutation == "update" else "revoke_user_sub"
    original_mutation = getattr(crud, name)

    def observed_query(state):
        statement = str(state.statement.compile(dialect=mysql.dialect()))
        if "FOR UPDATE" in statement:
            order.append("row-lock")
            assert state.session is db
            assert "users.bot_id =" in statement
            assert "users.username =" in statement

    def observed_mutation(*args, **kwargs):
        order.append("mutation")
        return original_mutation(*args, **kwargs)

    event.listen(db, "do_orm_execute", observed_query)
    monkeypatch.setattr(crud, name, observed_mutation)
    try:
        if mutation == "update":
            bot_access.update_user(db, user, bot_access.BotAccessUserModify(device_limit=3))
        else:
            bot_access.revoke_user_sub(db, user)
    finally:
        event.remove(db, "do_orm_execute", observed_query)
    assert order[0] == "row-lock", "mutation must follow a SELECT FOR UPDATE"
    assert "mutation" in order
    assert order.count("row-lock") == 1


def test_fallback_mutation_locks_are_released_without_retaining_user_keys(db):
    for index in range(50):
        with bot_access._user_mutation_guard(db, 1, f"user_{index}"):
            assert len(bot_access._mutation_locks) == 1
        assert not bot_access._mutation_locks


def test_mutations_succeed_with_one_connection_pool_without_advisory_sql(
    client, projection_cluster, tmp_path, monkeypatch
):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'single-connection.sqlite3'}",
        pool_size=1,
        max_overflow=0,
        pool_timeout=0.1,
    )

    # Exercise the former MySQL-only branch with a real one-connection pool.
    # SQLite functions replace only the external advisory-lock server boundary.
    @event.listens_for(engine, "connect")
    def advisory_functions(connection, _record):
        connection.create_function("GET_LOCK", 2, lambda *_args: 1)
        connection.create_function("RELEASE_LOCK", 1, lambda *_args: 1)

    statements = []

    @event.listens_for(engine, "before_cursor_execute")
    def observed_sql(_connection, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    Base.metadata.create_all(engine)
    monkeypatch.setattr(engine.dialect, "name", "mysql")
    try:
        with sessionmaker(bind=engine)() as session:
            bot = Bot(username="single_pool_bot")
            session.add(bot)
            session.commit()
            created = bot_access.create_user(
                session, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload())
            )
            updated = bot_access.update_user(session, created, bot_access.BotAccessUserModify(device_limit=3))
            revoked = bot_access.revoke_user_sub(session, updated)
            assert revoked.device_limit == 3
        assert not any("GET_LOCK" in sql or "RELEASE_LOCK" in sql for sql in statements)
    finally:
        engine.dispose()


@pytest.mark.parametrize("mutation", ["create", "update", "revoke"])
def test_post_commit_reload_does_not_hold_local_guard_while_waiting_for_pool(
    client, db, projection_cluster, monkeypatch, mutation
):
    if mutation != "create":
        assert client.post("/api/bot-access/users", headers=_auth(), json=_create_payload()).status_code == 200
    committed = False
    guards_during_reload = []
    observed_sessions = []
    original_commit = bot_access._commit_user

    def mark_committed(_session):
        nonlocal committed
        committed = True

    def observe_reload(state):
        if committed:
            guards_during_reload.append(bool(bot_access._mutation_locks))

    def observed_commit(session, user):
        observed_sessions.append(session)
        event.listen(session, "after_commit", mark_committed)
        event.listen(session, "do_orm_execute", observe_reload)
        original_commit(session, user)

    monkeypatch.setattr(bot_access, "_commit_user", observed_commit)
    try:
        if mutation == "create":
            response = client.post("/api/bot-access/users", headers=_auth(), json=_create_payload())
        elif mutation == "update":
            response = client.put("/api/bot-access/users/own_user", headers=_auth(), json={"device_limit": 3})
        else:
            response = client.post("/api/bot-access/users/own_user/revoke_sub", headers=_auth())
    finally:
        for session in observed_sessions:
            event.remove(session, "after_commit", mark_committed)
            event.remove(session, "do_orm_execute", observe_reload)
    assert response.status_code == 200
    assert guards_during_reload
    assert not any(guards_during_reload), "post-commit connection acquisition must happen after releasing the guard"


def test_local_lock_waiters_release_read_connections_before_waiting(client, projection_cluster, tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'waiter-pool.sqlite3'}",
        connect_args={"check_same_thread": False},
        pool_size=2,
        max_overflow=0,
        pool_timeout=0.1,
    )
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    with sessions() as seed:
        bot = Bot(username="waiter_pool_bot")
        seed.add(bot)
        seed.commit()
        bot_access.create_user(seed, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    loaded = [Event(), Event(), Event()]
    start = [Event(), Event(), Event()]
    active_reset, resume_active = Event(), Event()

    def request(index):
        with sessions() as session:
            dbuser = session.query(User).filter_by(username="own_user").one()
            if index == 0:
                original_rollback = session.rollback
                paused = False

                def pause_after_read_connection_release():
                    nonlocal paused
                    original_rollback()
                    if not paused:
                        paused = True
                        active_reset.set()
                        assert resume_active.wait(5)

                monkeypatch.setattr(session, "rollback", pause_after_read_connection_release)
            loaded[index].set()
            assert start[index].wait(5)
            bot_access.update_user(session, dbuser, bot_access.BotAccessUserModify(device_limit=3))

    try:
        with ThreadPoolExecutor(max_workers=3) as executor:
            active = executor.submit(request, 0)
            waiter = executor.submit(request, 1)
            assert loaded[0].wait(5) and loaded[1].wait(5)
            start[0].set()
            assert active_reset.wait(5)
            start[1].set()
            late_waiter = executor.submit(request, 2)
            assert loaded[2].wait(5)
            start[2].set()
            resume_active.set()
            active.result(timeout=5)
            waiter.result(timeout=5)
            late_waiter.result(timeout=5)
        with sessions() as check:
            assert check.query(User).filter_by(username="own_user").one().device_limit == 3
        assert not bot_access._mutation_locks
    finally:
        for gate in start:
            gate.set()
        resume_active.set()
        engine.dispose()


def test_uncertain_commit_does_not_overwrite_newer_confirmed_worker_state(
    client, projection_cluster, tmp_path, monkeypatch, caplog
):
    from sqlalchemy.exc import OperationalError

    master, ready, _, _, events = projection_cluster
    engine = create_engine(
        f"sqlite:///{tmp_path / 'lost-commit-ack.sqlite3'}", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    secret = "lost-ack-secret-must-not-be-logged"
    latest_id = None
    try:
        with sessions() as seed:
            bot = Bot(username="lost_ack_bot")
            seed.add(bot)
            seed.commit()
            bot_id = bot.id
            bot_access.create_user(seed, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))

        @contextmanager
        def session_factory():
            with sessions() as session:
                if current_thread().name.startswith("xray-pool"):
                    original_commit = session.commit

                    def lose_ack_after_peer():
                        nonlocal latest_id
                        original_commit()
                        with sessions() as peer:
                            peer_user = peer.query(User).filter_by(username="own_user").one()
                            peer_user = crud.revoke_user_sub(peer, peer_user, commit=False)
                            peer_user = crud.ensure_subscription_token(peer, peer_user, commit=False)
                            latest_id = peer_user.proxies[0].settings["id"]
                            peer.commit()
                        events.append(("peer", "confirmed", None))
                        raise OperationalError("COMMIT", {}, RuntimeError(secret), connection_invalidated=True)

                    monkeypatch.setattr(session, "commit", lose_ack_after_peer)
                yield session

        with pytest.raises(HTTPException) as failed:
            asyncio.run(bot_access.run_mutation(bot_id, "revoke", session_factory=session_factory, username="own_user"))
        assert failed.value.status_code == 503
        bot_access._delivery_executor.futures[-1].result(timeout=5)
        with sessions() as check:
            assert check.query(User).filter_by(username="own_user").one().proxies[0].settings["id"] == latest_id
        assert str(next(iter(master.users.values())).id) == latest_id
        assert str(next(iter(ready.users.values())).id) == latest_id
        assert secret not in caplog.text and "Traceback" not in caplog.text
        assert "commit_uncertain" in caplog.text
    finally:
        engine.dispose()


def test_external_create_accepts_standard_bot_user_namespace(client, db, monkeypatch):
    calls = []
    monkeypatch.setattr(operations.StrictUserProjection, "apply_available", lambda self, **_kwargs: calls.append(self))
    response = client.post("/api/bot-access/users", headers=_auth(), json=_create_payload(username="12345_1"))
    assert response.status_code == 200
    assert db.query(User).filter(User.username == "12345_1").first() is not None
    assert len(calls) == 1


@pytest.mark.parametrize("mutation", ["update", "revoke"])
def test_unready_running_node_is_skipped_then_recovers(client, db, monkeypatch, mutation):
    assert client.post("/api/bot-access/users", headers=_auth(), json=_create_payload()).status_code == 200
    events = []
    master = ProjectionClient("master", events)
    node_api = ProjectionClient("node", events)
    node = SimpleNamespace(api=node_api, _started=True, _session_id=None, inbound_tags=[])
    monkeypatch.setattr(xray, "api", master)
    monkeypatch.setattr(xray, "master_inbound_tags", [])
    monkeypatch.setattr(xray, "nodes", {7: node})
    old = db.query(User).filter(User.username == "own_user").one()
    old_token = old.subscription_token

    def mutate():
        if mutation == "update":
            return client.put("/api/bot-access/users/own_user", headers=_auth(), json={"device_limit": 3})
        return client.post("/api/bot-access/users/own_user/revoke_sub", headers=_auth())

    assert mutate().status_code == 200
    assert all(step[0] != "node" for step in events)
    db.expire_all()
    current = db.query(User).filter(User.username == "own_user").one()
    if mutation == "update":
        assert current.device_limit == 3
    else:
        assert current.subscription_token != old_token
    node._session_id = "recovered"
    assert mutate().status_code == 200
    assert any(step[0] == "node" for step in events)


def test_slow_commit_leaves_http_worker_available_and_owns_session(tmp_path, monkeypatch):
    import asyncio
    from threading import BoundedSemaphore

    import anyio
    import httpx

    engine = create_engine(f"sqlite:///{tmp_path / 'http-isolation.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    with sessions() as seed:
        seed.add(Bot(username="bot_a", api_token_hash=_token_hash(TOKEN_A)))
        seed.commit()
    monkeypatch.setattr(bot_access, "_strict_slots", BoundedSemaphore(1))
    started, release = Event(), Event()
    threads = []

    def owned_session():
        threads.append(("open", current_thread().name))
        with sessions() as session:
            yield session
        threads.append(("close", current_thread().name))

    original_commit = bot_access._commit_user

    def slow_commit(session, user):
        threads.append(("commit", current_thread().name))
        started.set()
        assert release.wait(5)
        original_commit(session, user)

    app = FastAPI()
    app.include_router(bot_access_router.router)
    app.dependency_overrides[get_db] = owned_session
    app.dependency_overrides[bot_access.mutation_session_factory] = lambda: contextmanager(owned_session)

    @app.get("/unrelated")
    def unrelated():
        return {"ok": True}

    monkeypatch.setattr(crud, "create_subscription_token", lambda username: "isolated-token")
    monkeypatch.setattr(bot_access, "_commit_user", slow_commit)
    monkeypatch.setattr(bot_access, "project_user_access", lambda *_args: None)
    monkeypatch.setattr(xray, "operations", operations, raising=False)
    monkeypatch.setattr(
        xray,
        "config",
        SimpleNamespace(
            inbounds_by_protocol={"vless": [{"tag": "default-vless"}]},
            inbounds_by_tag={"default-vless": {"tag": "default-vless"}},
        ),
        raising=False,
    )

    async def scenario():
        limiter = anyio.to_thread.current_default_thread_limiter()
        previous = limiter.total_tokens
        limiter.total_tokens = 1
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                pending = asyncio.create_task(
                    client.post("/api/bot-access/users", headers=_auth(), json=_create_payload())
                )
                try:
                    for _ in range(100):
                        if started.is_set():
                            break
                        await asyncio.sleep(0.01)
                    assert started.is_set()
                    rejected = await asyncio.wait_for(
                        client.post(
                            "/api/bot-access/users", headers=_auth(), json=_create_payload(username="overflow_user")
                        ),
                        timeout=0.5,
                    )
                    assert rejected.status_code == 503
                    response = await asyncio.wait_for(client.get("/unrelated"), timeout=0.5)
                    assert response.status_code == 200
                finally:
                    release.set()
                    response = await pending
                    assert response.status_code == 200
        finally:
            limiter.total_tokens = previous

    try:
        asyncio.run(scenario())
        assert [step for step, _ in threads] == ["open", "close", "open", "commit", "close"]
        assert threads[0][1] == threads[1][1]
        assert len({name for _, name in threads[2:]}) == 1
        assert all(name.startswith("xray-pool") for _, name in threads)
    finally:
        engine.dispose()


def test_configured_relevant_node_without_runtime_transport_does_not_block_creation(client, db, monkeypatch):
    from app.db.models import Node
    from app.models.node import NodeStatus

    node = Node(name="recovering", address="127.0.0.1", port=62050, api_port=62051, status=NodeStatus.connecting)
    db.add(node)
    db.commit()
    healthy = ProjectionClient("healthy")
    monkeypatch.setattr(
        xray,
        "nodes",
        {
            8: SimpleNamespace(api=healthy, _started=True, _session_id="ready", inbound_tags=[]),
        },
    )
    response = client.post("/api/bot-access/users", headers=_auth(), json=_create_payload())
    assert response.status_code == 200
    assert len(healthy.users) == 1
    assert db.query(User).filter(User.username == "own_user").first() is not None


def test_failed_endpoint_is_reported_for_retry(client, db, monkeypatch):
    bot = db.query(Bot).filter_by(username="bot_a").one()
    user = bot_access.create_user(db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    failed = ProjectionClient("failed")
    failed.fail_add = 1
    monkeypatch.setattr(
        xray, "nodes", {7: SimpleNamespace(api=failed, _started=True, _session_id="ready", inbound_tags=[])}
    )
    failures = operations.StrictUserProjection(user, previous=None).apply_available()
    assert failures == {(7, "default-vless")}


def test_delivery_reconciles_revoked_key_after_user_changes_owner(client, db, monkeypatch):
    first = db.query(Bot).filter_by(username="bot_a").one()
    second = db.query(Bot).filter_by(username="bot_b").one()
    user = bot_access.create_user(db, first, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    first_id, user_id = first.id, user.id
    old_key = user.proxies[0].settings["id"]
    bot_access.revoke_user_sub(db, user)
    user.bot_id = second.id
    db.commit()
    ready = ProjectionClient("ready")
    monkeypatch.setattr(
        xray, "nodes", {7: SimpleNamespace(api=ready, _started=True, _session_id="ready", inbound_tags=[])}
    )
    bot_access.project_user_access(first_id, user_id, lambda: nullcontext(db), reconcile_owner=True)
    assert len(ready.users) == 1
    assert str(next(iter(ready.users.values())).id) != old_key


def test_failed_delivery_retries_only_failed_node_with_latest_state(client, db, monkeypatch):
    import time

    healthy = ProjectionClient("healthy")
    failed = ProjectionClient("failed")
    failed.fail_add = 1
    monkeypatch.setattr(
        xray,
        "nodes",
        {
            7: SimpleNamespace(api=failed, _started=True, _session_id="ready", inbound_tags=[]),
            8: SimpleNamespace(api=healthy, _started=True, _session_id="ready", inbound_tags=[]),
        },
    )
    bot_id = db.query(Bot).filter_by(username="bot_a").one().id
    sessions = sessionmaker(bind=db.get_bind())
    asyncio.run(
        bot_access.run_mutation(
            bot_id,
            "create",
            session_factory=sessions,
            payload=bot_access.BotAccessUserCreate.model_validate(_create_payload()),
        )
    )
    deadline = time.monotonic() + 5
    while not healthy.users and time.monotonic() < deadline:
        time.sleep(0.02)
    assert len(healthy.users) == 1
    assert failed.users == {}
    healthy_events = list(healthy.events)
    deadline = time.monotonic() + 5
    while not failed.users and time.monotonic() < deadline:
        time.sleep(0.02)
    assert failed.users == healthy.users
    assert healthy.events == healthy_events


def test_failed_delivery_rechecks_state_on_successful_nodes(client, db, monkeypatch):
    bot = db.query(Bot).filter_by(username="bot_a").one()
    user = bot_access.create_user(db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    bot_id, user_id = bot.id, user.id
    attempts = []

    def apply(projection, **kwargs):
        attempts.append((bool(projection.current.accounts), kwargs.get("targets_only")))
        if len(attempts) == 1:
            db.get(User, user_id).status = UserStatus.disabled
            db.commit()
            return {(7, "default-vless")}
        return set()

    monkeypatch.setattr(operations.StrictUserProjection, "apply_available", apply)
    bot_access.project_user_access(bot_id, user_id, lambda: nullcontext(db))
    assert attempts == [(True, None), (False, None)]


def test_retry_removes_deleted_user_by_original_email(client, db, monkeypatch):
    bot = db.query(Bot).filter_by(username="bot_a").one()
    user = bot_access.create_user(db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    bot_id, user_id = bot.id, user.id
    email = f"{user.id}.{user.username}"
    ready = ProjectionClient("ready")
    account = operations.user_projection(user).accounts["default-vless"]
    ready.users[("default-vless", email)] = account
    db.delete(user)
    db.commit()
    monkeypatch.setattr(
        xray, "nodes", {7: SimpleNamespace(api=ready, _started=True, _session_id="ready", inbound_tags=[])}
    )
    bot_access.project_user_access(bot_id, user_id, lambda: nullcontext(db), True, {(7, "default-vless")}, email)
    assert ready.users == {}


def test_revoke_reconciles_after_transfer_between_commit_and_delivery(client, monkeypatch, tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'revoke-transfer.sqlite3'}", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    with sessions() as session:
        first, second = Bot(username="first"), Bot(username="second")
        session.add_all([first, second])
        session.commit()
        user = bot_access.create_user(session, first, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
        first_id, second_id, user_id = first.id, second.id, user.id
        old_account = operations.user_projection(user).accounts["default-vless"]
    ready = ProjectionClient("ready")
    ready.users[("default-vless", old_account.email)] = old_account
    monkeypatch.setattr(
        xray, "nodes", {7: SimpleNamespace(api=ready, _started=True, _session_id="ready", inbound_tags=[])}
    )
    original_commit = bot_access._commit_user

    def transfer_after_commit(session, user):
        original_commit(session, user)
        with sessions() as other:
            moved = other.get(User, user_id)
            moved.bot_id = second_id
            other.commit()

    monkeypatch.setattr(bot_access, "_commit_user", transfer_after_commit)
    try:
        with pytest.raises(HTTPException) as error:
            asyncio.run(bot_access.run_mutation(first_id, "revoke", session_factory=sessions, username="own_user"))
        assert error.value.status_code == 404
        bot_access._delivery_executor.futures[-1].result(timeout=5)
        with sessions() as session:
            current_key = session.get(User, user_id).proxies[0].settings["id"]
        assert str(ready.users[("default-vless", old_account.email)].id) == current_key
        assert current_key != str(old_account.id)
    finally:
        engine.dispose()


def test_full_reconciliation_retains_failed_offline_endpoint(client, db, monkeypatch):
    bot = db.query(Bot).filter_by(username="bot_a").one()
    user = bot_access.create_user(db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    failed = ProjectionClient("offline")
    node = SimpleNamespace(api=failed, _started=False, _session_id=None, inbound_tags=[])
    monkeypatch.setattr(xray, "nodes", {7: node})
    pending = {(7, "default-vless")}
    result = bot_access.project_user_access(bot.id, user.id, lambda: nullcontext(db), True, None, None, pending)
    assert result == pending
    node._started, node._session_id = True, "ready"
    result = bot_access.project_user_access(bot.id, user.id, lambda: nullcontext(db), True, result)
    assert not result
    assert len(failed.users) == 1


def test_revoke_removes_canonical_email_after_deleted_before_delivery(client, monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'revoke-delete.sqlite3'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    with sessions() as session:
        bot = Bot(username="delete_owner")
        session.add(bot)
        session.commit()
        user = bot_access.create_user(session, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
        bot_id, user_id = bot.id, user.id
        old_account = operations.user_projection(user).accounts["default-vless"]
    ready = ProjectionClient("ready")
    ready.users[("default-vless", old_account.email)] = old_account
    monkeypatch.setattr(
        xray, "nodes", {7: SimpleNamespace(api=ready, _started=True, _session_id="ready", inbound_tags=[])}
    )
    original_commit = bot_access._commit_user

    def delete_after_commit(session, user):
        original_commit(session, user)
        with sessions() as other:
            other.delete(other.get(User, user_id))
            other.commit()

    monkeypatch.setattr(bot_access, "_commit_user", delete_after_commit)
    try:
        with pytest.raises(HTTPException) as error:
            asyncio.run(bot_access.run_mutation(bot_id, "revoke", session_factory=sessions, username="OWN_USER"))
        assert error.value.status_code == 404
        bot_access._delivery_executor.futures[-1].result(timeout=5)
        assert ready.users == {}
    finally:
        engine.dispose()


def test_failed_targets_survive_database_error_after_rpc(client, db, monkeypatch):
    bot = db.query(Bot).filter_by(username="bot_a").one()
    user = bot_access.create_user(db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    reads = 0
    observed = set()

    def sessions():
        nonlocal reads
        reads += 1
        if reads > 1:
            raise RuntimeError("database unavailable")
        return nullcontext(db)

    monkeypatch.setattr(
        operations.StrictUserProjection, "apply_available", lambda *_args, **_kwargs: {(7, "default-vless")}
    )
    with pytest.raises(RuntimeError, match="database unavailable"):
        bot_access.project_user_access(bot.id, user.id, sessions, observed_failures=observed)
    assert observed == {(7, "default-vless")}


def test_recovery_worker_start_failure_rejects_mutation_before_commit(client, db, monkeypatch):
    bot_id = db.query(Bot).filter_by(username="bot_a").one().id
    delivery_slots, recovery_slots = BoundedSemaphore(1), BoundedSemaphore(1)
    monkeypatch.setattr(bot_access, "_delivery_slots", delivery_slots)
    monkeypatch.setattr(bot_access, "_recovery_slots", recovery_slots)

    def fail():
        raise RuntimeError("thread limit")

    monkeypatch.setattr(bot_access._recovery_queue, "ensure_started", fail)
    sessions = sessionmaker(bind=db.get_bind())
    with pytest.raises(HTTPException) as error:
        asyncio.run(
            bot_access.run_mutation(
                bot_id,
                "create",
                session_factory=sessions,
                payload=bot_access.BotAccessUserCreate.model_validate(_create_payload()),
            )
        )
    assert error.value.status_code == 503
    assert db.query(User).filter_by(username="own_user").first() is None
    assert delivery_slots.acquire(blocking=False)
    assert recovery_slots.acquire(blocking=False)
    delivery_slots.release()
    recovery_slots.release()


def test_retry_reads_new_key_and_does_not_repeat_healthy_endpoint(client, db, monkeypatch):
    captured = []
    queued = Event()
    healthy, failed = ProjectionClient("healthy"), ProjectionClient("failed")
    failed.fail_add = 1
    monkeypatch.setattr(
        xray,
        "nodes",
        {
            7: SimpleNamespace(api=failed, _started=True, _session_id="ready", inbound_tags=[]),
            8: SimpleNamespace(api=healthy, _started=True, _session_id="ready", inbound_tags=[]),
        },
    )

    def enqueue(_key, runner, targets, full):
        captured.append((runner, targets, full))
        bot_access._recovery_slots.release()
        queued.set()

    monkeypatch.setattr(bot_access._recovery_queue, "enqueue", enqueue)
    bot_id = db.query(Bot).filter_by(username="bot_a").one().id
    sessions = sessionmaker(bind=db.get_bind())
    asyncio.run(
        bot_access.run_mutation(
            bot_id,
            "create",
            session_factory=sessions,
            payload=bot_access.BotAccessUserCreate.model_validate(_create_payload()),
        )
    )
    assert queued.wait(5)
    healthy_events = list(healthy.events)
    with sessions() as session:
        user = session.query(User).filter_by(username="own_user").one()
        user.proxies[0].settings = {
            **user.proxies[0].settings,
            "id": "00000000-0000-0000-0000-000000000001",
        }
        session.commit()
    runner, targets, full = captured[0]
    assert not runner(targets, full)
    assert str(next(iter(failed.users.values())).id) == "00000000-0000-0000-0000-000000000001"
    assert healthy.events == healthy_events


def test_failed_rpc_then_db_error_enqueues_full_retry_with_targets(client, db, monkeypatch):
    captured = []
    queued = Event()
    count = 0
    sessions = sessionmaker(bind=db.get_bind())
    bot_id = db.query(Bot).filter_by(username="bot_a").one().id

    def session_factory():
        nonlocal count
        count += 1
        if count == 3:
            raise RuntimeError("database unavailable after RPC")
        return sessions()

    def enqueue(_key, _runner, targets, full):
        captured.append((targets, full))
        bot_access._recovery_slots.release()
        queued.set()

    failed = ProjectionClient("failed")
    failed.fail_add = 1
    monkeypatch.setattr(
        xray, "nodes", {7: SimpleNamespace(api=failed, _started=True, _session_id="ready", inbound_tags=[])}
    )
    monkeypatch.setattr(bot_access._recovery_queue, "enqueue", enqueue)
    asyncio.run(
        bot_access.run_mutation(
            bot_id,
            "create",
            session_factory=session_factory,
            payload=bot_access.BotAccessUserCreate.model_validate(_create_payload()),
        )
    )
    assert queued.wait(5)
    assert captured == [({(7, "default-vless")}, True)]


def test_full_recovery_queue_rejects_mutation_before_commit(client, db, monkeypatch):
    slots = BoundedSemaphore(1)
    assert slots.acquire(blocking=False)
    monkeypatch.setattr(bot_access, "_recovery_slots", slots)
    bot_id = db.query(Bot).filter_by(username="bot_a").one().id
    sessions = sessionmaker(bind=db.get_bind())
    with pytest.raises(HTTPException) as error:
        asyncio.run(
            bot_access.run_mutation(
                bot_id,
                "create",
                session_factory=sessions,
                payload=bot_access.BotAccessUserCreate.model_validate(_create_payload()),
            )
        )
    assert error.value.status_code == 503
    assert db.query(User).filter_by(username="own_user").first() is None
    slots.release()


def test_revoke_records_durable_node_obligation_in_same_transaction(client, db, monkeypatch):
    from app.db.models import BotAccessRevocation, Node

    bot = db.query(Bot).filter_by(username="bot_a").one()
    user = bot_access.create_user(db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    db.add(Node(id=101, name="offline", address="127.0.0.1", port=62050, api_port=62051))
    db.commit()
    monkeypatch.setattr("app.services.bot_access_delivery.schedule_ready_nodes", lambda: None)
    bot_access.revoke_user_sub(db, user)
    pending = db.query(BotAccessRevocation).filter_by(node_id=101, user_id=user.id).all()
    assert len(pending) == 1
    assert pending[0].email == f"{user.id}.{user.username}"


def test_pending_revocation_survives_worker_restart_and_clears_after_delivery(client, db, monkeypatch):
    from app.db.models import BotAccessRevocation, Node
    from app.services.bot_access_delivery import drain_node

    bot = db.query(Bot).filter_by(username="bot_a").one()
    user = bot_access.create_user(db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    db.add(Node(id=101, name="offline", address="127.0.0.1", port=62050, api_port=62051))
    db.commit()
    monkeypatch.setattr("app.services.bot_access_delivery.schedule_ready_nodes", lambda: None)
    node_api = ProjectionClient("offline")
    old = operations.user_projection(user).accounts["default-vless"]
    node_api.users[("default-vless", old.email)] = old
    bot_access.revoke_user_sub(db, user)
    node = SimpleNamespace(
        api=node_api, _started=True, _session_id="session", inbound_tags=[], _bot_access_runtime_tags={"default-vless"}
    )
    monkeypatch.setattr(xray, "nodes", {101: node})
    sessions = sessionmaker(bind=db.get_bind())
    assert drain_node(101, sessions) is True
    db.expire_all()
    assert db.query(BotAccessRevocation).count() == 0
    assert node_api.users[("default-vless", old.email)].id != old.id


def test_failed_recovery_does_not_forget_revocation(client, db, monkeypatch):
    from app.db.models import BotAccessRevocation, Node
    from app.services.bot_access_delivery import drain_node

    bot = db.query(Bot).filter_by(username="bot_a").one()
    user = bot_access.create_user(db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    db.add(Node(id=101, name="offline", address="127.0.0.1", port=62050, api_port=62051))
    db.commit()
    monkeypatch.setattr("app.services.bot_access_delivery.schedule_ready_nodes", lambda: None)
    bot_access.revoke_user_sub(db, user)
    failed = ProjectionClient("unavailable")
    failed.fail_add = 1
    monkeypatch.setattr(
        xray,
        "nodes",
        {
            101: SimpleNamespace(
                api=failed,
                _started=True,
                _session_id="session",
                inbound_tags=[],
                _bot_access_runtime_tags={"default-vless"},
            )
        },
    )
    sessions = sessionmaker(bind=db.get_bind())
    assert drain_node(101, sessions) is False
    db.expire_all()
    assert db.query(BotAccessRevocation).count() == 1
    assert drain_node(101, sessions) is True
    db.expire_all()
    assert db.query(BotAccessRevocation).count() == 0


def test_old_delivery_cannot_erase_newer_revocation(client, db, monkeypatch):
    from app.db.models import BotAccessRevocation, Node
    from app.services.bot_access_delivery import drain_node

    bot = db.query(Bot).filter_by(username="bot_a").one()
    user = bot_access.create_user(db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    db.add(Node(id=101, name="offline", address="127.0.0.1", port=62050, api_port=62051))
    db.commit()
    monkeypatch.setattr("app.services.bot_access_delivery.schedule_ready_nodes", lambda: None)
    bot_access.revoke_user_sub(db, user)
    original_id = db.query(BotAccessRevocation.id).scalar()
    api = ProjectionClient("ready")
    monkeypatch.setattr(
        xray,
        "nodes",
        {
            101: SimpleNamespace(
                api=api,
                _started=True,
                _session_id="session",
                inbound_tags=[],
                _bot_access_runtime_tags={"default-vless"},
            )
        },
    )
    original_project = bot_access.project_user_access

    def concurrent_revocation(*args, **kwargs):
        monkeypatch.setattr(bot_access, "project_user_access", original_project)
        bot_access.revoke_user_sub(db, user)
        return original_project(*args, **kwargs)

    monkeypatch.setattr(bot_access, "project_user_access", concurrent_revocation)
    sessions = sessionmaker(bind=db.get_bind())
    assert drain_node(101, sessions) is True
    db.expire_all()
    assert db.query(BotAccessRevocation).filter_by(id=original_id).count() == 0
    assert db.query(BotAccessRevocation).count() == 1
    assert drain_node(101, sessions) is True
    db.expire_all()
    assert db.query(BotAccessRevocation).count() == 0


def test_rollback_revoke_does_not_leave_delivery_obligation(client, db, monkeypatch):
    from app.db.models import BotAccessRevocation, Node

    bot = db.query(Bot).filter_by(username="bot_a").one()
    user = bot_access.create_user(db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    db.add(Node(id=101, name="offline", address="127.0.0.1", port=62050, api_port=62051))
    db.commit()
    original_id = user.proxies[0].settings["id"]
    with monkeypatch.context() as scoped:
        scoped.setattr(db, "commit", lambda: (_ for _ in ()).throw(RuntimeError("commit failed")))
        with pytest.raises(bot_access._CommitUncertain):
            bot_access.revoke_user_sub(db, user)
    db.rollback()
    db.expire_all()
    assert db.query(BotAccessRevocation).count() == 0
    assert db.query(User).filter_by(id=user.id).one().proxies[0].settings["id"] == original_id


def test_recovery_removes_saved_email_when_user_id_was_reused(client, db, monkeypatch):
    from app.db.models import BotAccessRevocation, Node
    from app.services.bot_access_delivery import drain_node

    bot = db.query(Bot).filter_by(username="bot_a").one()
    user = bot_access.create_user(db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    db.add(Node(id=101, name="offline", address="127.0.0.1", port=62050, api_port=62051))
    db.commit()
    monkeypatch.setattr("app.services.bot_access_delivery.schedule_ready_nodes", lambda: None)
    old = operations.user_projection(user).accounts["default-vless"]
    bot_access.revoke_user_sub(db, user)
    user.username = "replacement"
    db.commit()
    api = ProjectionClient("ready")
    api.users[("default-vless", old.email)] = old
    monkeypatch.setattr(
        xray,
        "nodes",
        {
            101: SimpleNamespace(
                api=api,
                _started=True,
                _session_id="session",
                inbound_tags=[],
                _bot_access_runtime_tags={"default-vless"},
            )
        },
    )
    assert drain_node(101, sessionmaker(bind=db.get_bind())) is True
    db.expire_all()
    assert ("default-vless", old.email) not in api.users
    assert db.query(BotAccessRevocation).count() == 0


def test_failed_revocation_does_not_starve_later_users(client, db, monkeypatch):
    from datetime import datetime, timedelta

    from app.db.models import BotAccessRevocation, Node
    from app.services.bot_access_delivery import drain_node

    db.add(Node(id=101, name="offline", address="127.0.0.1", port=62050, api_port=62051))
    db.flush()
    now = datetime.utcnow()
    for i in range(105):
        db.add(
            BotAccessRevocation(
                node_id=101,
                bot_id=1,
                user_id=i + 1,
                email=f"{i + 1}.user",
                created_at=now + timedelta(microseconds=i),
            )
        )
    db.commit()
    node = SimpleNamespace(
        api=ProjectionClient("ready"),
        _started=True,
        _session_id="session",
        inbound_tags=[],
        _bot_access_runtime_tags={"default-vless"},
    )
    monkeypatch.setattr(xray, "nodes", {101: node})
    delivered = []

    def project(_bot_id, user_id, *_args, **_kwargs):
        if user_id == 1:
            return {(101, "default-vless")}
        delivered.append(user_id)
        return set()

    monkeypatch.setattr(bot_access, "project_user_access", project)
    sessions = sessionmaker(bind=db.get_bind())
    assert drain_node(101, sessions) is False
    assert drain_node(101, sessions) is False
    db.expire_all()
    assert 105 in delivered
    assert [row.user_id for row in db.query(BotAccessRevocation).all()] == [1]


def test_old_runtime_inbound_is_cleaned_even_after_tag_was_removed(client, db, monkeypatch):
    from app.db.models import BotAccessRevocation, Node
    from app.services.bot_access_delivery import drain_node

    bot = db.query(Bot).filter_by(username="bot_a").one()
    user = bot_access.create_user(db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    db.add(Node(id=101, name="offline", address="127.0.0.1", port=62050, api_port=62051))
    db.commit()
    monkeypatch.setattr("app.services.bot_access_delivery.schedule_ready_nodes", lambda: None)
    old = operations.user_projection(user).accounts["default-vless"]
    bot_access.revoke_user_sub(db, user)
    api = ProjectionClient("ready")
    api.users[("retired-tag", old.email)] = old
    node = SimpleNamespace(
        api=api,
        _started=True,
        _session_id="session",
        inbound_tags=["default-vless"],
        _bot_access_runtime_tags={"retired-tag"},
    )
    monkeypatch.setattr(xray, "nodes", {101: node})
    assert drain_node(101, sessionmaker(bind=db.get_bind())) is True
    db.expire_all()
    assert ("retired-tag", old.email) not in api.users
    assert db.query(BotAccessRevocation).count() == 0


def test_unknown_runtime_requires_full_sync_before_ack(client, db, monkeypatch):
    from app.db.models import BotAccessRevocation, Node
    from app.services.bot_access_delivery import drain_node

    bot = db.query(Bot).filter_by(username="bot_a").one()
    user = bot_access.create_user(db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    db.add(Node(id=101, name="offline", address="127.0.0.1", port=62050, api_port=62051))
    db.commit()
    monkeypatch.setattr("app.services.bot_access_delivery.schedule_ready_nodes", lambda: None)
    bot_access.revoke_user_sub(db, user)
    node = SimpleNamespace(api=ProjectionClient("ready"), _started=True, _session_id="session", inbound_tags=[])
    monkeypatch.setattr(xray, "nodes", {101: node})
    requested = []
    monkeypatch.setattr(operations, "restart_node", lambda node_id, **kwargs: requested.append(node_id))
    assert drain_node(101, sessionmaker(bind=db.get_bind())) is False
    db.expire_all()
    assert requested == [101] and db.query(BotAccessRevocation).count() == 1
    node._bot_access_runtime_tags = {"default-vless"}
    assert drain_node(101, sessionmaker(bind=db.get_bind())) is True
    db.expire_all()
    assert db.query(BotAccessRevocation).count() == 0


def test_unrecognized_config_does_not_repeat_restart_or_ack(client, db, monkeypatch):
    from app.db.models import BotAccessRevocation, Node
    from app.services.bot_access_delivery import drain_node

    bot = db.query(Bot).filter_by(username="bot_a").one()
    user = bot_access.create_user(db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    db.add(Node(id=101, name="offline", address="127.0.0.1", port=62050, api_port=62051))
    db.commit()
    monkeypatch.setattr("app.services.bot_access_delivery.schedule_ready_nodes", lambda: None)
    bot_access.revoke_user_sub(db, user)
    node = SimpleNamespace(api=ProjectionClient("ready"), _started=True, _session_id="session", inbound_tags=[])
    monkeypatch.setattr(xray, "nodes", {101: node})
    requested = []

    def restart(node_id, **_kwargs):
        requested.append(node_id)
        operations._remember_applied_inbounds(node, '{"inbounds":["unexpected"]}')

    monkeypatch.setattr(operations, "restart_node", restart)
    sessions = sessionmaker(bind=db.get_bind())
    assert drain_node(101, sessions) is False
    assert drain_node(101, sessions) is False
    db.expire_all()
    assert requested == [101] and db.query(BotAccessRevocation).count() == 1


def test_soft_reconnect_schedules_durable_revocation_without_restart(client, db, monkeypatch):
    from threading import Event

    from app.db.models import BotAccessRevocation, Node
    from app.models.node import NodeStatus
    from app.services import bot_access_delivery

    bot = db.query(Bot).filter_by(username="bot_a").one()
    user = bot_access.create_user(db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    db.add(Node(id=101, name="offline", address="127.0.0.1", port=62050, api_port=62051, status=NodeStatus.connecting))
    db.commit()
    monkeypatch.setattr(bot_access_delivery, "schedule_ready_nodes", lambda: None)
    api = ProjectionClient("offline")
    old = operations.user_projection(user).accounts["default-vless"]
    api.users[("default-vless", old.email)] = old
    bot_access.revoke_user_sub(db, user)
    node = SimpleNamespace(
        api=api,
        _started=True,
        _session_id="session",
        inbound_tags=[],
        _bot_access_runtime_tags={"default-vless"},
        try_restore=lambda: True,
        get_version=lambda: "test",
    )
    monkeypatch.setattr(xray, "nodes", {101: node})
    sessions = sessionmaker(bind=db.get_bind())
    monkeypatch.setattr(operations, "GetDB", sessions)
    monkeypatch.setattr(operations, "_change_node_status", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(operations, "_cascade_kwargs", lambda *_args: {"role": "direct"})
    monkeypatch.setattr(operations, "_blocked_user_ids", lambda *_args: set())
    done = Event()
    original_drain = bot_access_delivery.drain_node

    def drain(node_id):
        result = original_drain(node_id, sessions)
        if result:
            done.set()
        return result

    monkeypatch.setattr(bot_access_delivery, "drain_node", drain)
    assert operations._connect_node_impl(101) is True
    assert done.wait(5)
    db.expire_all()
    assert db.query(BotAccessRevocation).count() == 0
    assert api.users[("default-vless", old.email)].id != old.id


def test_retired_tag_failure_with_concurrent_update_does_not_lose_debt(client, db, monkeypatch):
    from app.db.models import BotAccessRevocation, Node
    from app.services.bot_access_delivery import drain_node

    bot = db.query(Bot).filter_by(username="bot_a").one()
    user = bot_access.create_user(db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    db.add(Node(id=101, name="offline", address="127.0.0.1", port=62050, api_port=62051))
    db.commit()
    monkeypatch.setattr("app.services.bot_access_delivery.schedule_ready_nodes", lambda: None)
    old = operations.user_projection(user).accounts["default-vless"]
    bot_access.revoke_user_sub(db, user)
    api = ProjectionClient("ready")
    api.users[("retired-tag", old.email)] = old
    original_remove = api.remove_inbound_user
    calls = []

    def fail_once(**kwargs):
        calls.append(kwargs["tag"])
        if len(calls) == 1:
            user.status = UserStatus.disabled
            db.commit()
            raise RuntimeError("network failure")
        return original_remove(**kwargs)

    monkeypatch.setattr(api, "remove_inbound_user", fail_once)
    node = SimpleNamespace(
        api=api,
        _started=True,
        _session_id="session",
        inbound_tags=["default-vless"],
        _bot_access_runtime_tags={"retired-tag"},
    )
    monkeypatch.setattr(xray, "nodes", {101: node})
    assert drain_node(101, sessionmaker(bind=db.get_bind())) is True
    db.expire_all()
    assert calls == ["retired-tag", "retired-tag"]
    assert ("retired-tag", old.email) not in api.users
    assert db.query(BotAccessRevocation).count() == 0


def test_uncertain_commit_starts_durable_delivery(client, db, monkeypatch):
    from app.db.models import BotAccessRevocation, Node
    from app.services import bot_access_delivery

    bot = db.query(Bot).filter_by(username="bot_a").one()
    user = bot_access.create_user(db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    db.add(Node(id=101, name="offline", address="127.0.0.1", port=62050, api_port=62051))
    db.commit()
    old = operations.user_projection(user).accounts["default-vless"]
    api = ProjectionClient("ready")
    api.users[("retired-tag", old.email)] = old
    node = SimpleNamespace(
        api=api,
        _started=True,
        _session_id="session",
        inbound_tags=["default-vless"],
        _bot_access_runtime_tags={"retired-tag"},
    )
    monkeypatch.setattr(xray, "nodes", {101: node})
    sessions = sessionmaker(bind=db.get_bind())
    monkeypatch.setattr(
        bot_access_delivery, "schedule_ready_nodes", lambda: bot_access_delivery.drain_node(101, sessions)
    )
    commit = db.commit

    def committed_but_ack_lost():
        commit()
        raise RuntimeError("commit acknowledgement lost")

    monkeypatch.setattr(db, "commit", committed_but_ack_lost)
    with pytest.raises(bot_access._CommitUncertain):
        bot_access.revoke_user_sub(db, user)
    db.expire_all()
    assert ("retired-tag", old.email) not in api.users
    assert db.query(BotAccessRevocation).count() == 0


def test_unknown_runtime_runs_real_restart_before_ack(client, db, monkeypatch):
    from app.db.models import BotAccessRevocation, Node
    from app.models.node import NodeStatus
    from app.services import bot_access_delivery
    from app.xray.node_operations import NodeOperationScheduler
    from tests.test_node_operations import Executor

    bot = db.query(Bot).filter_by(username="bot_a").one()
    user = bot_access.create_user(db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    db.add(Node(id=101, name="offline", address="127.0.0.1", port=62050, api_port=62051, status=NodeStatus.connected))
    db.commit()
    monkeypatch.setattr(bot_access_delivery, "schedule_ready_nodes", lambda: None)
    old = operations.user_projection(user).accounts["default-vless"]
    bot_access.revoke_user_sub(db, user)
    api = ProjectionClient("ready")
    api.users[("retired-tag", old.email)] = old
    restarted = []

    def restart(*, config_json):
        restarted.append(config_json)
        api.users.clear()

    node = SimpleNamespace(
        api=api, _started=True, _session_id="session", connected=True, inbound_tags=[], restart=restart
    )
    monkeypatch.setattr(xray, "nodes", {101: node})
    sessions = sessionmaker(bind=db.get_bind())
    monkeypatch.setattr(operations, "GetDB", sessions)
    monkeypatch.setattr(operations, "_cascade_kwargs", lambda *_args: {"role": "direct"})
    monkeypatch.setattr(operations, "_blocked_user_ids", lambda *_args: set())
    monkeypatch.setattr(
        operations, "node_config_json", lambda *_args: '{"inbounds":[{"protocol":"vless","tag":"default-vless"}]}'
    )
    executor = Executor()
    scheduler = NodeOperationScheduler(executor, operations._execute_node_operation, lambda: {}, concurrency=1)
    monkeypatch.setattr(operations, "get_node_scheduler", lambda: scheduler)
    scheduled = []
    monkeypatch.setattr(bot_access_delivery, "schedule_node", lambda node_id: scheduled.append(node_id))
    assert bot_access_delivery.drain_node(101, sessions) is False
    assert len(executor.jobs) == 1
    executor.run()
    assert len(restarted) == 1 and scheduled == [101]
    assert node._bot_access_runtime_tags == {"default-vless"}
    assert bot_access_delivery.drain_node(101, sessions) is True
    db.expire_all()
    assert db.query(BotAccessRevocation).count() == 0
    assert ("retired-tag", old.email) not in api.users
    assert api.users[("default-vless", old.email)].id != old.id


@pytest.mark.parametrize("revoke", [True, False], ids=["subscription-reset", "proxy-edit"])
def test_panel_key_change_survives_database_failure_and_soft_restore(client, db, monkeypatch, revoke):
    """Мягкое восстановление после перезапуска панели доставляет последний ключ."""
    from uuid import uuid4

    from sqlalchemy.exc import SQLAlchemyError

    from app import scheduler
    from app.db.models import BotAccessRevocation, Node
    from app.models.node import NodeStatus
    from app.models.user import UserModify
    from app.services import bot_access_delivery
    from app.xray.node_operations import NodeOperationScheduler
    from tests.test_node_operations import Executor

    bot = db.query(Bot).filter_by(username="bot_a").one()
    user = bot_access.create_user(db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    user.bot = None
    node_id = 101
    db.add(
        Node(
            id=node_id,
            name="edge",
            address="127.0.0.1",
            port=62050,
            api_port=62051,
            status=NodeStatus.connecting,
            control_session_id="session",
        )
    )
    db.commit()
    tag = "default-vless"
    old = operations.user_projection(user).accounts[tag]
    api = ProjectionClient("edge")
    api.users[(tag, old.email)] = old
    first_transport = SimpleNamespace(api=api, _started=True, _session_id="session")
    monkeypatch.setattr(xray, "nodes", {node_id: first_transport})
    monkeypatch.setattr(bot_access_delivery, "schedule_ready_nodes", lambda: None)
    if revoke:
        crud.revoke_user_sub(db, user)
    else:
        crud.update_user(db, user, UserModify.model_validate({"proxies": {"vless": {"id": str(uuid4())}}}))
    first_rotation = operations.user_projection(user).accounts[tag]

    def database_unavailable():
        raise SQLAlchemyError("temporary pool failure")

    monkeypatch.setattr(operations, "GetDB", database_unavailable)
    # Scheduled retries from the old process are discarded when the panel restarts.
    monkeypatch.setattr(scheduler, "add_job", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(bot_access_delivery, "schedule_node", lambda _node_id: None)
    operations._alter_inbound_user.__wrapped__(api, tag, first_rotation, node_id, user.id)
    assert not api.events
    assert api.users[(tag, old.email)].id == old.id
    sessions = sessionmaker(bind=db.get_bind())
    with sessions() as session:
        debt = session.query(BotAccessRevocation).filter_by(node_id=node_id, user_id=user.id).one()
        assert debt.email == old.email

    # The worker must load the current key rather than replay the failed attempt.
    crud.revoke_user_sub(db, user)
    current = operations.user_projection(user).accounts[tag]
    assert current.id not in (old.id, first_rotation.id)

    restored_transport = SimpleNamespace(
        api=api,
        _started=True,
        _session_id="session",
        connected=True,
        try_restore=lambda: True,
        get_version=lambda: "test",
        restart=lambda *, config_json: api.users.clear(),
    )
    monkeypatch.setattr(xray, "nodes", {node_id: restored_transport})
    monkeypatch.setattr(operations, "GetDB", sessions)
    monkeypatch.setattr(operations, "_change_node_status", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(operations, "_cascade_kwargs", lambda *_args: {"role": "direct"})
    monkeypatch.setattr(operations, "_blocked_user_ids", lambda *_args: set())
    monkeypatch.setattr(
        operations, "node_config_json", lambda *_args: '{"inbounds":[{"protocol":"vless","tag":"default-vless"}]}'
    )
    executor = Executor()
    node_scheduler = NodeOperationScheduler(executor, operations._execute_node_operation, lambda: {}, concurrency=1)
    monkeypatch.setattr(operations, "get_node_scheduler", lambda: node_scheduler)
    scheduled = []
    monkeypatch.setattr(bot_access_delivery, "schedule_node", scheduled.append)

    assert operations._connect_node_impl(node_id) is True
    assert api.users[(tag, old.email)].id == old.id
    assert scheduled == [node_id]
    assert bot_access_delivery.drain_node(scheduled.pop(), sessions) is False
    assert len(executor.jobs) == 1
    executor.run()
    assert scheduled == [node_id]
    assert bot_access_delivery.drain_node(scheduled.pop(), sessions) is True
    assert api.users[(tag, old.email)].id == current.id
    with sessions() as session:
        assert session.query(BotAccessRevocation).count() == 0


def test_proxy_edit_rolls_back_if_durable_delivery_cannot_be_recorded(client, db):
    """Ошибка записи задания откатывает ключ даже при создании записи инбаунда."""
    from uuid import uuid4

    from sqlalchemy.exc import SQLAlchemyError

    from app.db.models import BotAccessRevocation, Node, ProxyInbound
    from app.models.user import UserModify

    bot = db.query(Bot).filter_by(username="bot_a").one()
    user = bot_access.create_user(db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    db.add(Node(id=101, name="edge", address="127.0.0.1", port=62050, api_port=62051))
    db.commit()
    old_settings = dict(user.proxies[0].settings)
    assert db.query(ProxyInbound).filter_by(tag="default-vless").count() == 0

    def fail_insert(_conn, _cursor, statement, *args):
        if statement.startswith("INSERT INTO bot_access_revocations"):
            raise SQLAlchemyError("delivery write failed")

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", fail_insert)
    try:
        edit = UserModify.model_validate({"proxies": {"vless": {"id": str(uuid4())}}, "inbounds": {"vless": []}})
        with pytest.raises(SQLAlchemyError, match="delivery write failed"):
            crud.update_user(db, user, edit)
        db.rollback()
    finally:
        event.remove(engine, "before_cursor_execute", fail_insert)

    assert user.proxies[0].settings == old_settings
    assert db.query(ProxyInbound).filter_by(tag="default-vless").count() == 0
    assert db.query(BotAccessRevocation).count() == 0


def test_expiration_revocation_is_retried_and_preserves_a_renewed_user(client, db, monkeypatch):
    """После ошибки удаления повтор применяет актуальный статус каждого пользователя."""
    from app.db.models import BotAccessRevocation, Node
    from app.services import bot_access_delivery as delivery

    bot = db.query(Bot).filter_by(username="bot_a").one()
    users = [
        bot_access.create_user(
            db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload(username=username))
        )
        for username in ("expired_user", "renewed_user")
    ]
    db.add(Node(id=101, name="remote", address="127.0.0.1", port=62050, api_port=62051))
    api = ProjectionClient("ready")
    tag = "default-vless"
    account_keys = []
    for user in users:
        old_account = operations.user_projection(user).accounts[tag]
        key = (tag, old_account.email)
        api.users[key] = old_account
        account_keys.append(key)
        crud.update_user_status(db, user, UserStatus.expired, commit=False)
    delivery.record_users_access(db, [delivery.describe_access(user) for user in users])
    db.commit()

    node = SimpleNamespace(api=api, _started=True, _session_id="session", _bot_access_runtime_tags={tag})
    monkeypatch.setattr(xray, "nodes", {101: node})
    sessions = sessionmaker(bind=db.get_bind())
    monkeypatch.setattr(api, "fail_remove", True)
    # Force both initial attempts to fail, leaving committed work behind.
    remove = api.remove_inbound_user

    def unavailable(**kwargs):
        api.fail_remove = True
        remove(**kwargs)

    monkeypatch.setattr(api, "remove_inbound_user", unavailable)
    assert delivery.drain_node(101, sessions) is False
    assert db.query(BotAccessRevocation).count() == 2

    crud.update_user_status(db, users[1], UserStatus.active)
    monkeypatch.setattr(api, "remove_inbound_user", remove)
    assert delivery.drain_node(101, sessions) is True
    assert db.query(BotAccessRevocation).count() == 0
    assert account_keys[0] not in api.users
    assert api.users[account_keys[1]].id == operations.user_projection(users[1]).accounts[tag].id


def test_master_access_retry_has_no_remote_writes(client, db, monkeypatch):
    """Сбой RPC и смена процесса оставляют работу на повтор только для master."""
    from app.services import bot_access_delivery as delivery

    bot = db.query(Bot).filter_by(username="bot_a").one()
    user = bot_access.create_user(db, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    tag = "default-vless"
    previous = operations.user_projection(user).accounts[tag]
    remote = ProjectionClient("ready")
    xray.api.users[(tag, previous.email)] = previous
    remote.users[(tag, previous.email)] = previous
    crud.update_user_status(db, user, UserStatus.limited)
    change = delivery.describe_access(user)
    monkeypatch.setattr(
        xray, "nodes", {101: SimpleNamespace(api=remote, _started=True, _session_id="session", inbound_tags={tag})}
    )
    core = SimpleNamespace(process=object(), restarting=False)
    monkeypatch.setattr(xray, "core", core, raising=False)
    sessions = sessionmaker(bind=db.get_bind())
    monkeypatch.setattr(delivery, "_master_pending", {(change.user_id, change.email): change})
    xray.api.fail_remove = True
    assert delivery._drain_master_access(None, True, sessions)
    assert (tag, previous.email) in xray.api.users

    remove = xray.api.remove_inbound_user

    def replace_process(**kwargs):
        remove(**kwargs)
        core.process = object()
        xray.api.users[(tag, previous.email)] = previous

    monkeypatch.setattr(xray.api, "remove_inbound_user", replace_process)
    assert delivery._drain_master_access(None, True, sessions)
    assert delivery._master_pending
    monkeypatch.setattr(xray.api, "remove_inbound_user", remove)
    assert delivery._drain_master_access(None, True, sessions) == set()
    assert not delivery._master_pending
    assert (tag, previous.email) not in xray.api.users
    assert not remote.events

    events = xray.api.events.copy()
    core.process = None
    delivery._master_pending[(change.user_id, change.email)] = change
    assert delivery._drain_master_access(None, True, sessions) == set()
    assert not delivery._master_pending
    assert xray.api.events == events


def test_access_obligation_inserts_are_batched_across_many_nodes(db):
    """Изменение одного пользователя сохраняется пакетно даже для 201 ноды."""
    from app.db.models import BotAccessRevocation, Node
    from app.services import bot_access_delivery as delivery

    db.add_all(
        [Node(id=i, name=f"node{i}", address=f"node{i}.example", port=62050, api_port=62051) for i in range(1, 202)]
    )
    db.commit()
    inserts = []

    def statements(_connection, _cursor, statement, *_args):
        if statement.startswith("INSERT INTO bot_access_revocations"):
            inserts.append(statement)

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", statements)
    try:
        delivery.record_user_access(db, db.query(User).filter_by(username="foreign_user").one())
        db.commit()
    finally:
        event.remove(engine, "before_cursor_execute", statements)
    assert db.query(BotAccessRevocation).count() == 201
    assert len(inserts) == 3


def test_expiration_revocation_does_not_contact_disabled_node(client, db, monkeypatch):
    """Долг сохраняется, даже когда у выключенной ноды осталась устаревшая сессия."""
    from app.db.models import BotAccessRevocation, Node
    from app.models.node import NodeStatus
    from app.services import bot_access_delivery as delivery

    db.add(Node(id=101, name="disabled", address="127.0.0.1", port=62050, api_port=62051, status=NodeStatus.disabled))
    user = db.query(User).filter_by(username="foreign_user").one()
    crud.update_user_status(db, user, UserStatus.expired, commit=False)
    delivery.record_user_access(db, user)
    db.commit()
    api = ProjectionClient("disabled")
    monkeypatch.setattr(xray, "nodes", {101: SimpleNamespace(api=api, _started=True, _session_id="stale")})
    restarts = []
    monkeypatch.setattr(operations, "restart_node", lambda *args, **kwargs: restarts.append(args))
    assert delivery.drain_node(101, sessionmaker(bind=db.get_bind())) is True
    assert db.query(BotAccessRevocation).count() == 1
    assert not api.events and not restarts


def test_operator_disable_enqueues_offline_node(db, monkeypatch):
    from app.db import crud
    from app.db.models import BotAccessRevocation, Node
    from app.models.user import UserModify

    user = db.query(User).filter_by(username="foreign_user").one()
    db.add(Node(id=102, name="offline2", address="127.0.0.1", port=62050, api_port=62051))
    db.commit()
    monkeypatch.setattr("app.services.bot_access_delivery.schedule_ready_nodes", lambda: None)
    queued = []
    monkeypatch.setattr("app.services.bot_access_delivery.queue_master_access", queued.extend)
    crud.update_user(db, user, UserModify(status="disabled"))
    assert user.status == UserStatus.disabled
    debt = db.query(BotAccessRevocation).filter_by(node_id=102, user_id=user.id).one()
    assert debt.email == f"{user.id}.{user.username}"
    previous = debt.id
    crud.update_user(db, user, UserModify(status="active"))
    assert user.status == UserStatus.active
    assert db.query(BotAccessRevocation).filter_by(node_id=102, user_id=user.id).one().id != previous
    assert [change.user_id for change in queued] == [user.id, user.id]


def test_quota_reset_replaces_pending_removal_for_offline_node(db, monkeypatch):
    from app.db import crud
    from app.db.models import BotAccessRevocation, Node

    user = db.query(User).filter_by(username="foreign_user").one()
    db.add(Node(id=102, name="offline2", address="127.0.0.1", port=62050, api_port=62051))
    user.status = UserStatus.limited
    db.commit()
    from app.services import bot_access_delivery

    monkeypatch.setattr(bot_access_delivery, "schedule_ready_nodes", lambda: None)
    queued = []
    monkeypatch.setattr(bot_access_delivery, "queue_master_access", queued.extend)
    bot_access_delivery.record_user_access(db, user)
    db.commit()
    debts = db.query(BotAccessRevocation).filter_by(node_id=102, user_id=user.id)
    previous = debts.one().id
    crud.reset_user_data_usage(db, user)
    assert user.status == UserStatus.active
    assert debts.one().id != previous
    assert [change.user_id for change in queued] == [user.id]


def test_admin_put_queues_current_access_without_background_snapshot(db, monkeypatch):
    from unittest.mock import MagicMock

    from fastapi import BackgroundTasks

    from app.models.user import UserModify
    from app.services import bot_access_delivery

    monkeypatch.setitem(sys.modules, "app.utils.report", MagicMock())
    spec = importlib.util.spec_from_file_location("admin_user_router_under_test", _ROOT / "app/routers/user.py")
    router = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(router)
    monkeypatch.setattr(router.UserResponse, "model_validate", lambda value: value)
    user = db.query(User).filter_by(username="foreign_user").one()
    queued = []
    monkeypatch.setattr(bot_access_delivery, "queue_master_access", queued.extend)
    monkeypatch.setattr(bot_access_delivery, "schedule_ready_nodes", lambda: None)
    for status in ("active", "disabled", "active"):
        bg = BackgroundTasks()
        router.modify_user(UserModify(status=status), bg, None, db, user, None)
        assert all(task.func not in (operations.update_user, operations.remove_user) for task in bg.tasks)
    assert [change.user_id for change in queued] == [user.id] * 3
    bg = BackgroundTasks()
    router.reset_user_data_usage(bg, db, user, None)
    assert all(task.func != operations.add_user for task in bg.tasks)


@pytest.mark.parametrize("owner", ["bot_b", None])
def test_panel_mutation_rejects_wrong_or_unconfirmed_owner(db, owner):
    from app.models.user import UserModify

    user = db.query(User).filter_by(username="foreign_user").one()
    user.username = "42_1"
    if not owner:
        user.bot = None
    db.commit()
    with pytest.raises(ValueError, match="owner"):
        crud.update_user(db, user, UserModify(status="disabled", expected_bot_username="bot_a"))
    db.rollback()
    assert user.status == UserStatus.active


@pytest.mark.usefixtures("client")
def test_delayed_admin_create_cannot_restore_banned_master(db, monkeypatch):
    from unittest.mock import MagicMock

    from fastapi import BackgroundTasks

    from app.models.user import UserCreate, UserModify
    from app.services import bot_access_delivery as delivery

    monkeypatch.setitem(sys.modules, "app.utils.report", MagicMock())
    spec = importlib.util.spec_from_file_location("admin_create_router", _ROOT / "app/routers/user.py")
    router = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(router)
    monkeypatch.setattr(router.UserResponse, "model_validate", lambda value: value)
    monkeypatch.setattr(crud, "get_admin", lambda *_: None)
    pending = []
    monkeypatch.setattr(delivery, "queue_master_access", pending.extend)
    monkeypatch.setattr(delivery, "schedule_ready_nodes", lambda: None)
    bg = BackgroundTasks()
    user = router.add_user(
        UserCreate.model_validate(_create_payload(bot_username="bot_b", inbounds={"vless": ["default-vless"]})),
        bg,
        None,
        db,
        SimpleNamespace(username="admin"),
    )
    assert not bg.tasks
    assert len(pending) == 1
    assert user.inbounds.get("vless") and user.status == UserStatus.active, (user.inbounds, user.status, user.proxies)
    account = operations.user_projection(user).accounts["default-vless"]
    crud.update_user(db, user, UserModify(status="disabled", expected_bot_username="bot_b"))
    assert len(pending) == 2
    key = ("default-vless", account.email)
    xray.api.users[key] = account
    for change in reversed(pending):
        bot_access.project_user_access(
            change.bot_id,
            change.user_id,
            lambda: nullcontext(db),
            reconcile_owner=True,
            targets_only={("master", "default-vless")},
            email=change.email,
        )
        assert key not in xray.api.users


@pytest.mark.parametrize(
    "quota,expected", [(10, UserStatus.limited), (0, UserStatus.active), (None, UserStatus.limited)]
)
def test_extension_preserves_usage_and_only_restores_when_entitled(db, monkeypatch, quota, expected):
    from datetime import UTC, datetime, timedelta

    from app.models.user import UserModify
    from app.services import bot_access_delivery as delivery

    monkeypatch.setattr(delivery, "queue_master_access", lambda _: None)
    monkeypatch.setattr(delivery, "schedule_ready_nodes", lambda: None)
    user = db.query(User).filter_by(username="foreign_user").one()
    user.data_limit = user.used_traffic = 10 * 2**30
    user.status = UserStatus.limited
    user.data_limit_reset_strategy = "month"
    db.commit()
    reset = user.last_traffic_reset_time
    end = int((datetime.now(UTC) + timedelta(days=60)).timestamp())
    modify = UserModify(
        status="active",
        expire=end,
        data_limit=quota * 2**30 if quota is not None else None,
        expected_bot_username="bot_b",
    )
    crud.update_user(db, user, modify)
    assert user.used_traffic == 10 * 2**30 and user.status == expected
    assert user.expire == end and user.last_traffic_reset_time == reset
