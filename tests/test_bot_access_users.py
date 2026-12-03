"""Пользовательский API стороннего бота и границы его bearer-токена."""

from __future__ import annotations

import hashlib
import importlib.util
import pathlib
import sys
import types
from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

_share_stub = types.ModuleType("app.subscription.share")
_share_stub.generate_v2ray_links = lambda *args, **kwargs: []
sys.modules.setdefault("app.subscription.share", _share_stub)

from app import xray
from app.db import crud, get_db
from app.db.base import Base
from app.db.models import Bot, NotificationReminder, User, UserDevice
from app.models import admin as admin_models
from app.models.admin import Admin
from app.models.user import ReminderType, UserStatus
from app.xray import operations
from config import NOTIFY_DAYS_LEFT
from xray_api import exceptions as xray_exc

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
            8: SimpleNamespace(api=offline, _started=False, _session_id=None, inbound_tags=[]),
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
def test_projection_failure_rolls_back_and_restores_changed_endpoints(
    client, db, projection_cluster, mutation, failed_endpoint, caplog
):
    master, ready, offline, excluded, events = projection_cluster
    old_settings = old_token = old_revoked_at = None
    if mutation != "create":
        assert client.post("/api/bot-access/users", headers=_auth(), json=_create_payload()).status_code == 200
        own = db.query(User).filter_by(username="own_user").one()
        old_settings = dict(own.proxies[0].settings)
        old_token, old_revoked_at = own.subscription_token, own.sub_revoked_at
        db.add(UserDevice(user_id=own.id, hwid="device", status="active"))
        for threshold in NOTIFY_DAYS_LEFT:
            db.add(NotificationReminder(user_id=own.id, type=ReminderType.expiration_date, threshold=threshold))
        db.commit()
    old_master, old_ready = dict(master.users), dict(ready.users)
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
        if mutation == "create":
            response = client.post("/api/bot-access/users", headers=_auth(), json=_create_payload())
        else:
            response = client.post("/api/bot-access/users/own_user/revoke_sub", headers=_auth())
    assert response.status_code == 503
    assert ("db", "commit", None) not in events
    db.expire_all()
    own = db.query(User).filter_by(username="own_user").first()
    if mutation == "create":
        assert own is None
    else:
        assert own.status == UserStatus.active
        assert own.expire is None
        assert own.device_limit is None
        assert own.proxies[0].settings == old_settings
        assert own.subscription_token == old_token
        assert own.sub_revoked_at == old_revoked_at
        assert db.query(UserDevice).filter_by(user_id=own.id).one().status == "active"
        assert db.query(NotificationReminder).filter_by(user_id=own.id).count() == len(NOTIFY_DAYS_LEFT)
    assert master.users == old_master
    assert ready.users == old_ready
    assert offline.users == excluded.users == {}
    node_id = "master" if failed_endpoint == "master" else "7"
    assert "bot=" in caplog.text and "user=" in caplog.text and f"node={node_id}" in caplog.text
    rollback_at = events.index(("db", "rollback", None))
    assert any(step[0] == failed_endpoint and step[1] == "remove" for step in events[rollback_at + 1 :])


@pytest.mark.parametrize("mutation", ["create", "update", "revoke"])
def test_projection_finishes_master_and_ready_node_before_commit(client, db, projection_cluster, mutation):
    master, ready, offline, excluded, events = projection_cluster
    if mutation != "create":
        assert client.post("/api/bot-access/users", headers=_auth(), json=_create_payload()).status_code == 200
    events.clear()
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
    assert events[-1] == ("db", "commit", None)
    assert ("master", "add", "default-vless") in events[:-1]
    assert ("ready", "add", "default-vless") in events[:-1]
    own = db.query(User).filter_by(username="own_user").one()
    assert str(next(iter(master.users.values())).id) == own.proxies[0].settings["id"]


def test_failed_compensation_logs_divergence_and_continues_other_endpoints(client, db, projection_cluster, caplog):
    master, ready, _, _, events = projection_cluster
    assert client.post("/api/bot-access/users", headers=_auth(), json=_create_payload()).status_code == 200
    old_master = dict(master.users)
    old_settings = dict(db.query(User).filter_by(username="own_user").one().proxies[0].settings)
    ready.fail_add = 2  # Mutation and compensation both fail on the same node.
    events.clear()
    response = client.post("/api/bot-access/users/own_user/revoke_sub", headers=_auth())
    assert response.status_code == 503
    assert master.users == old_master
    assert ready.users == {}
    db.expire_all()
    assert db.query(User).filter_by(username="own_user").one().proxies[0].settings == old_settings
    assert ("db", "commit", None) not in events
    assert "divergence" in caplog.text and "node=7" in caplog.text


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
    assert events[-1] == ("db", "commit", None)
