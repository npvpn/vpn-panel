"""Пользовательский API стороннего бота и границы его bearer-токена."""

from __future__ import annotations

import hashlib
import importlib.util
import pathlib
import sys
import types
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from threading import Event, current_thread
from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.dialects import mysql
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
from app.services import bot_access
from app.xray import operations
from config import NOTIFY_DAYS_LEFT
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
    app.dependency_overrides[bot_access.mutation_session_factory] = lambda: lambda: nullcontext(db)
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


@pytest.mark.parametrize(
    ("inbound", "expected"),
    [
        ({"network": "tcp", "tls": "reality"}, XTLSFlows.VISION),
        ({"network": "tcp", "tls": "tls"}, XTLSFlows.VISION),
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


def test_revoke_subscription_is_scoped_and_changes_link(client, db):
    created = client.post("/api/bot-access/users", headers=_auth(), json=_create_payload())
    old_url = created.json()["subscription_url"]

    response = client.post("/api/bot-access/users/own_user/revoke_sub", headers=_auth())

    assert response.status_code == 200
    assert response.json()["subscription_url"] != old_url
    assert client.post("/api/bot-access/users/foreign_user/revoke_sub", headers=_auth()).status_code == 404


def test_projection_preparation_failure_rolls_back_without_compensation(client, db, monkeypatch):
    compensated = []

    def unavailable_nodes(*args, **kwargs):
        raise RuntimeError("node query failed")

    monkeypatch.setattr(crud, "get_nodes", unavailable_nodes)
    monkeypatch.setattr(operations.StrictUserProjection, "compensate", lambda self: compensated.append(self))

    response = client.post("/api/bot-access/users", headers=_auth(), json=_create_payload())

    assert response.status_code == 503
    assert compensated == []
    assert db.query(User).filter_by(username="own_user").first() is None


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
    rollback_at = max(index for index, step in enumerate(events) if step == ("db", "rollback", None))
    assert any(step[0] == failed_endpoint and step[1] == "remove" for step in events[:rollback_at])
    assert all(step[0] == "db" for step in events[rollback_at + 1 :])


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


@pytest.mark.parametrize("first_mutation", ["disable", "revoke"])
def test_second_mutation_waits_until_failed_first_compensation_finishes(
    client, projection_cluster, monkeypatch, tmp_path, first_mutation
):
    master, ready, _, _, _ = projection_cluster
    engine = create_engine(f"sqlite:///{tmp_path / 'serialized.sqlite3'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    with sessions() as session:
        bot = Bot(username="concurrent_bot")
        session.add(bot)
        session.commit()
        bot_access.create_user(session, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
    compensating, release_compensation = Event(), Event()
    second_loaded, start_second, second_called, second_snapshot = Event(), Event(), Event(), Event()
    original_compensate = operations.StrictUserProjection.compensate
    original_snapshot = operations.user_projection

    def pause_compensation(projection):
        compensating.set()
        assert release_compensation.wait(5), "test did not release first compensation"
        original_compensate(projection)

    def record_snapshot(dbuser):
        if current_thread().name.endswith("_1"):
            second_snapshot.set()
        return original_snapshot(dbuser)

    monkeypatch.setattr(operations.StrictUserProjection, "compensate", pause_compensation)
    monkeypatch.setattr(operations, "user_projection", record_snapshot)

    def second_request():
        with sessions() as session:
            dbuser = session.query(User).filter_by(username="own_user").one()
            second_loaded.set()
            assert start_second.wait(5)
            second_called.set()
            bot_access.revoke_user_sub(session, dbuser)

    def first_request():
        with sessions() as session:
            dbuser = session.query(User).filter_by(username="own_user").one()
            try:
                if first_mutation == "disable":
                    bot_access.update_user(session, dbuser, bot_access.BotAccessUserModify(status="disabled"))
                else:
                    bot_access.revoke_user_sub(session, dbuser)
            except HTTPException as exc:
                return exc.status_code
            return 200

    try:
        # Reserve worker 0 so the stale preloaded second session uses worker 1.
        first_started, start_first = Event(), Event()

        def first_worker():
            first_started.set()
            assert start_first.wait(5)
            return first_request()

        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="strict-race") as executor:
            first = executor.submit(first_worker)
            assert first_started.wait(5)
            second = executor.submit(second_request)
            assert second_loaded.wait(5)
            if first_mutation == "disable":
                ready.fail_remove = True
            else:
                ready.fail_add = True
            start_first.set()
            assert compensating.wait(5)
            start_second.set()
            assert second_called.wait(5)
            try:
                overtook_compensation = second_snapshot.wait(0.2)
            finally:
                release_compensation.set()
            assert first.result(timeout=5) == 503
            second.result(timeout=5)
        assert not overtook_compensation, "second request took a snapshot during first compensation"
        with sessions() as session:
            final = session.query(User).filter_by(username="own_user").one()
            final_id = final.proxies[0].settings["id"]
        assert len(master.users) == len(ready.users) == 1
        assert str(next(iter(master.users.values())).id) == final_id
        assert str(next(iter(ready.users.values())).id) == final_id
    finally:
        start_first.set()
        start_second.set()
        release_compensation.set()
        engine.dispose()


@pytest.mark.parametrize("path", ["apply", "compensate"])
def test_strict_projection_logs_only_error_type_and_identity(client, db, projection_cluster, monkeypatch, caplog, path):
    master, ready, _, _, _ = projection_cluster
    assert client.post("/api/bot-access/users", headers=_auth(), json=_create_payload()).status_code == 200
    secret = "credential-canary-do-not-log"
    remote_error = "raw remote message " + secret
    failures = iter([True])
    original_add = ready.add_inbound_user

    def secret_error(**kwargs):
        if next(failures, False):
            try:
                raise ValueError("chained secret " + secret)
            except ValueError as cause:
                raise RuntimeError(remote_error) from cause
        return original_add(**kwargs)

    monkeypatch.setattr(ready, "add_inbound_user", secret_error)
    if path == "compensate":
        # Trigger initial failure safely; the subsequent old-state add raises the secret.
        ready.fail_remove = True
    response = client.post("/api/bot-access/users/own_user/revoke_sub", headers=_auth())
    assert response.status_code == 503
    records = [record for record in caplog.records if "[bot_access.projection]" in record.message]
    assert records
    if path == "compensate":
        assert any("divergence" in record.message for record in records)
    assert secret not in caplog.text
    assert remote_error not in caplog.text
    assert "Traceback" not in caplog.text
    assert all(record.exc_info is None for record in records)
    assert any("RuntimeError" in record.message for record in records)
    assert all(
        "bot=" in record.message and "user=" in record.message and "node=7" in record.message for record in records
    )


def test_failed_mutation_refreshes_a_user_loaded_before_previous_success(client, projection_cluster, tmp_path):
    master, ready, _, _, _ = projection_cluster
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
            ready.fail_add = True
            with pytest.raises(HTTPException) as failed:
                bot_access.revoke_user_sub(stale_session, stale)
            assert failed.value.status_code == 503
        with sessions() as check:
            assert check.query(User).filter_by(username="own_user").one().proxies[0].settings["id"] == latest_id
        assert str(next(iter(master.users.values())).id) == latest_id
        assert str(next(iter(ready.users.values())).id) == latest_id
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
def test_existing_user_is_reloaded_with_row_lock_before_snapshot(client, db, projection_cluster, monkeypatch, mutation):
    assert client.post("/api/bot-access/users", headers=_auth(), json=_create_payload()).status_code == 200
    order = []
    original_snapshot = operations.user_projection

    def observed_query(state):
        statement = str(state.statement.compile(dialect=mysql.dialect()))
        if "FOR UPDATE" in statement:
            order.append("row-lock")
            assert state.session is db
            assert "users.bot_id =" in statement
            assert "users.username =" in statement

    def observed_snapshot(dbuser):
        order.append("snapshot")
        return original_snapshot(dbuser)

    event.listen(db, "do_orm_execute", observed_query)
    monkeypatch.setattr(operations, "user_projection", observed_snapshot)
    try:
        if mutation == "update":
            response = client.put("/api/bot-access/users/own_user", headers=_auth(), json={"device_limit": 3})
        else:
            response = client.post("/api/bot-access/users/own_user/revoke_sub", headers=_auth())
    finally:
        event.remove(db, "do_orm_execute", observed_query)
    assert response.status_code == 200
    assert order[0] == "row-lock", "snapshot must follow a SELECT FOR UPDATE in the mutation session"
    assert order.count("row-lock") == 1


@pytest.mark.parametrize("mutation", ["create", "update", "revoke"])
def test_compensation_completes_before_mutation_transaction_is_rolled_back(
    client, db, projection_cluster, monkeypatch, mutation
):
    master, ready, _, _, events = projection_cluster
    if mutation != "create":
        assert client.post("/api/bot-access/users", headers=_auth(), json=_create_payload()).status_code == 200
    events.clear()
    transaction_during_compensation = []
    original_compensate = operations.StrictUserProjection.compensate

    def observed_compensation(projection):
        transaction_during_compensation.append(db.in_transaction())
        events.append(("projection", "compensate-start", None))
        original_compensate(projection)
        events.append(("projection", "compensate-end", None))

    monkeypatch.setattr(operations.StrictUserProjection, "compensate", observed_compensation)
    ready.fail_add = True
    if mutation == "create":
        response = client.post("/api/bot-access/users", headers=_auth(), json=_create_payload())
    elif mutation == "update":
        response = client.put("/api/bot-access/users/own_user", headers=_auth(), json={"device_limit": 3})
    else:
        response = client.post("/api/bot-access/users/own_user/revoke_sub", headers=_auth())
    assert response.status_code == 503
    assert transaction_during_compensation == [True]
    compensated = events.index(("projection", "compensate-end", None))
    assert events[compensated + 1 :] == [("db", "rollback", None)]
    assert not db.in_transaction()
    assert db.is_active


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
def test_post_commit_reload_does_not_hold_local_guard_while_waiting_for_pool(client, db, projection_cluster, mutation):
    if mutation != "create":
        assert client.post("/api/bot-access/users", headers=_auth(), json=_create_payload()).status_code == 200
    committed = False
    guards_during_reload = []

    def mark_committed(_session):
        nonlocal committed
        committed = True

    def observe_reload(state):
        if committed:
            guards_during_reload.append(bool(bot_access._mutation_locks))

    event.listen(db, "after_commit", mark_committed)
    event.listen(db, "do_orm_execute", observe_reload)
    try:
        if mutation == "create":
            response = client.post("/api/bot-access/users", headers=_auth(), json=_create_payload())
        elif mutation == "update":
            response = client.put("/api/bot-access/users/own_user", headers=_auth(), json={"device_limit": 3})
        else:
            response = client.post("/api/bot-access/users/own_user/revoke_sub", headers=_auth())
    finally:
        event.remove(db, "after_commit", mark_committed)
        event.remove(db, "do_orm_execute", observe_reload)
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


@pytest.mark.parametrize("outcome", ["not_committed", "committed"])
@pytest.mark.parametrize("mutation", ["create", "update", "revoke"])
def test_commit_failure_is_uncertain_without_network_compensation(
    client, db, projection_cluster, mutation, outcome, caplog
):
    master, ready, _, _, events = projection_cluster
    if mutation != "create":
        assert client.post("/api/bot-access/users", headers=_auth(), json=_create_payload()).status_code == 200
    events.clear()
    secret = "commit-secret-must-not-be-logged"

    def commit_error():
        from sqlalchemy.exc import OperationalError

        return OperationalError("COMMIT", {}, RuntimeError(secret), connection_invalidated=True)

    def mark_commit_start(_session):
        events.append(("db", "commit-attempt", None))
        if outcome == "not_committed":
            raise commit_error()

    def lose_commit_acknowledgement(_session):
        if outcome == "committed":
            raise commit_error()

    event.listen(db, "before_commit", mark_commit_start)
    event.listen(db, "after_commit", lose_commit_acknowledgement)
    try:
        with TestClient(client.app, raise_server_exceptions=False) as failing_client:
            if mutation == "create":
                response = failing_client.post("/api/bot-access/users", headers=_auth(), json=_create_payload())
            elif mutation == "update":
                response = failing_client.put(
                    "/api/bot-access/users/own_user", headers=_auth(), json={"device_limit": 3}
                )
            else:
                response = failing_client.post("/api/bot-access/users/own_user/revoke_sub", headers=_auth())
    finally:
        event.remove(db, "before_commit", mark_commit_start)
        event.remove(db, "after_commit", lose_commit_acknowledgement)
    assert response.status_code == 503
    commit_started = events.index(("db", "commit-attempt", None))
    assert all(step[0] == "db" for step in events[commit_started + 1 :]), "uncertain commit must never compensate XRay"
    assert master.users == ready.users
    assert len(master.users) == 1
    assert "commit_uncertain" in caplog.text
    assert "OperationalError" in caplog.text and "bot=" in caplog.text and "user=" in caplog.text
    assert secret not in caplog.text
    assert "Traceback" not in caplog.text
    assert all(record.exc_info is None for record in caplog.records if "[bot_access." in record.message)
    assert db.is_active
    assert not db.in_transaction()
    # The same session remains usable whether the database committed or rolled back.
    persisted = db.query(User).filter_by(username="own_user").first()
    if mutation == "create" and outcome == "not_committed":
        assert persisted is None
    else:
        assert persisted is not None
        if mutation == "update":
            assert persisted.device_limit == (3 if outcome == "committed" else None)
        updated = client.put("/api/bot-access/users/own_user", headers=_auth(), json={"device_limit": 5})
        assert updated.status_code == 200
        assert updated.json()["device_limit"] == 5
        assert (
            str(next(iter(master.users.values())).id)
            == db.query(User).filter_by(username="own_user").one().proxies[0].settings["id"]
        )


def test_uncertain_commit_does_not_overwrite_newer_confirmed_worker_state(
    client, projection_cluster, tmp_path, monkeypatch, caplog
):
    from sqlalchemy.exc import OperationalError

    master, ready, _, _, events = projection_cluster
    engine = create_engine(f"sqlite:///{tmp_path / 'lost-commit-ack.sqlite3'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    secret = "lost-ack-secret-must-not-be-logged"
    try:
        with sessions() as seed:
            bot = Bot(username="lost_ack_bot")
            seed.add(bot)
            seed.commit()
            bot_access.create_user(seed, bot, bot_access.BotAccessUserCreate.model_validate(_create_payload()))
        with sessions() as first:
            own = first.query(User).filter_by(username="own_user").one()
            original_commit = first.commit
            latest_id = None

            def commit_loses_ack_after_another_worker_confirms():
                nonlocal latest_id
                original_commit()  # The server committed and released its row lock.
                # A different web worker has its own local guard namespace. Run
                # its actual locked CRUD/projection transaction in another session.
                with sessions() as peer:
                    peer_user = (
                        peer.query(User).filter_by(username="own_user").populate_existing().with_for_update().one()
                    )
                    previous = operations.user_projection(peer_user)
                    peer_user = crud.revoke_user_sub(peer, peer_user, commit=False)
                    peer_user = crud.ensure_subscription_token(peer, peer_user, commit=False)
                    operations.StrictUserProjection(peer_user, previous).apply()
                    latest_id = peer_user.proxies[0].settings["id"]
                    peer.commit()
                events.append(("peer", "confirmed", None))
                raise OperationalError("COMMIT", {}, RuntimeError(secret), connection_invalidated=True)

            monkeypatch.setattr(first, "commit", commit_loses_ack_after_another_worker_confirms)
            with pytest.raises(HTTPException) as failed:
                bot_access.revoke_user_sub(first, own)
            assert failed.value.status_code == 503
        confirmed = events.index(("peer", "confirmed", None))
        assert not any(step[0] in ("master", "ready") for step in events[confirmed + 1 :])
        with sessions() as check:
            assert check.query(User).filter_by(username="own_user").one().proxies[0].settings["id"] == latest_id
        assert str(next(iter(master.users.values())).id) == latest_id
        assert str(next(iter(ready.users.values())).id) == latest_id
        assert secret not in caplog.text and "Traceback" not in caplog.text
        assert "commit_uncertain" in caplog.text
    finally:
        engine.dispose()


@pytest.mark.parametrize("username", ["123_456", "w123_456", "W123_45"])
def test_external_create_rejects_native_namespace_before_effects(client, db, monkeypatch, username):
    calls = []
    monkeypatch.setattr(operations.StrictUserProjection, "apply", lambda self: calls.append(self))
    response = client.post("/api/bot-access/users", headers=_auth(), json=_create_payload(username=username))
    assert response.status_code == 422
    assert db.query(User).filter(User.username == username).first() is None
    assert calls == []


@pytest.mark.parametrize("mutation", ["update", "revoke"])
def test_unready_running_node_rejects_before_projection_then_recovers(client, db, monkeypatch, mutation):
    assert client.post("/api/bot-access/users", headers=_auth(), json=_create_payload()).status_code == 200
    events = []
    master = ProjectionClient("master", events)
    node_api = ProjectionClient("node", events)
    node = SimpleNamespace(api=node_api, _started=True, _session_id=None, inbound_tags=[])
    monkeypatch.setattr(xray, "api", master)
    monkeypatch.setattr(xray, "master_inbound_tags", [])
    monkeypatch.setattr(xray, "nodes", {7: node})
    old = db.query(User).filter(User.username == "own_user").one()
    old_limit, old_token = old.device_limit, old.subscription_token

    def mutate():
        if mutation == "update":
            return client.put("/api/bot-access/users/own_user", headers=_auth(), json={"device_limit": 3})
        return client.post("/api/bot-access/users/own_user/revoke_sub", headers=_auth())

    assert mutate().status_code == 503
    assert events == []
    db.expire_all()
    current = db.query(User).filter(User.username == "own_user").one()
    assert (current.device_limit, current.subscription_token) == (old_limit, old_token)
    node._session_id = "recovered"
    assert mutate().status_code == 200
    assert any(step[0] == "node" for step in events)


def test_slow_strict_rpc_leaves_http_worker_available_and_owns_session(tmp_path, monkeypatch):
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

    def slow_projection(self):
        threads.append(("rpc", current_thread().name))
        started.set()
        assert release.wait(5)

    app = FastAPI()
    app.include_router(bot_access_router.router)
    app.dependency_overrides[get_db] = owned_session
    app.dependency_overrides[bot_access.mutation_session_factory] = lambda: contextmanager(owned_session)

    @app.get("/unrelated")
    def unrelated():
        return {"ok": True}

    monkeypatch.setattr(crud, "create_subscription_token", lambda username: "isolated-token")
    monkeypatch.setattr(operations.StrictUserProjection, "apply", slow_projection)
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
        assert [step for step, _ in threads] == ["open", "close", "open", "rpc", "close"]
        assert threads[0][1] == threads[1][1]
        assert len({name for _, name in threads[2:]}) == 1
        assert all(name.startswith("xray-pool") for _, name in threads)
    finally:
        engine.dispose()


def test_configured_relevant_node_without_runtime_transport_returns_503(client, db, monkeypatch, caplog):
    from app.db.models import Node
    from app.models.node import NodeStatus

    node = Node(name="recovering", address="127.0.0.1", port=62050, api_port=62051, status=NodeStatus.connecting)
    db.add(node)
    db.commit()
    calls = []
    monkeypatch.setattr(operations, "_project_inbound_strict", lambda *_args: calls.append(True))
    with caplog.at_level("ERROR"):
        response = client.post("/api/bot-access/users", headers=_auth(), json=_create_payload())
    assert response.status_code == 503
    assert calls == []
    assert db.query(User).filter(User.username == "own_user").first() is None
    assert any("error_type=RuntimeError" in record.message and "bot=" in record.message for record in caplog.records)
