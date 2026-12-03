"""Пользовательский API стороннего бота и границы его bearer-токена."""

from __future__ import annotations

import hashlib
import importlib.util
import pathlib
import sys
import types
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

_share_stub = types.ModuleType("app.subscription.share")
_share_stub.generate_v2ray_links = lambda *args, **kwargs: []
sys.modules.setdefault("app.subscription.share", _share_stub)

from app import xray
from app.db import crud, get_db
from app.db.base import Base
from app.db.models import Bot, User
from app.models import admin as admin_models
from app.models.admin import Admin
from app.models.user import UserStatus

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
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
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
    app = FastAPI()
    app.include_router(bot_access_router.router)

    @app.get("/api/user")
    @app.get("/api/hosts")
    def old_admin_route(admin: Admin = Depends(Admin.get_current)):
        return {"username": admin.username}

    app.dependency_overrides[get_db] = lambda: db
    monkeypatch.setattr(
        xray,
        "operations",
        SimpleNamespace(
            add_user=Mock(),
            update_user=Mock(),
            remove_user=Mock(),
        ),
        raising=False,
    )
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
    return TestClient(app)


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
    xray.operations.remove_user.assert_called_once()
    xray.operations.update_user.assert_not_called()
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
    xray.operations.add_user.reset_mock()

    response = client.put(
        "/api/bot-access/users/own_user",
        headers=_auth(),
        json={"expire": 1},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "expired"
    xray.operations.remove_user.assert_called_once()
    xray.operations.update_user.assert_not_called()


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


def test_duplicate_username_returns_conflict(client):
    assert client.post("/api/bot-access/users", headers=_auth(), json=_create_payload()).status_code == 200
    assert client.post("/api/bot-access/users", headers=_auth(), json=_create_payload()).status_code == 409


def test_revoke_subscription_is_scoped_and_changes_link(client, db):
    created = client.post("/api/bot-access/users", headers=_auth(), json=_create_payload())
    old_url = created.json()["subscription_url"]

    response = client.post("/api/bot-access/users/own_user/revoke_sub", headers=_auth())

    assert response.status_code == 200
    assert response.json()["subscription_url"] != old_url
    assert client.post("/api/bot-access/users/foreign_user/revoke_sub", headers=_auth()).status_code == 404


def test_revoke_subscription_does_not_update_disabled_user_in_xray(client):
    created = client.post("/api/bot-access/users", headers=_auth(), json=_create_payload())
    assert created.status_code == 200
    disabled = client.put(
        "/api/bot-access/users/own_user",
        headers=_auth(),
        json={"status": "disabled"},
    )
    assert disabled.status_code == 200
    xray.operations.update_user.reset_mock()

    response = client.post("/api/bot-access/users/own_user/revoke_sub", headers=_auth())

    assert response.status_code == 200
    assert response.json()["subscription_url"].endswith("/sub/second-sub-token")
    xray.operations.update_user.assert_not_called()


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
