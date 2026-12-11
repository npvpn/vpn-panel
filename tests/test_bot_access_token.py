import hashlib
import importlib.util
import json
import pathlib
import sys
import types
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime, timedelta
from threading import Barrier, Event

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

# Model imports reach app.subscription.share through app.models.user. This test
# only needs the managed bot tables, so avoid subscription rendering machinery.
_share_stub = types.ModuleType("app.subscription.share")
_share_stub.generate_v2ray_links = lambda *args, **kwargs: []
sys.modules.setdefault("app.subscription.share", _share_stub)

from app.db import get_db
from app.db.base import Base
from app.db.models import Bot, BotAccessRevokedSource, BotSettings, ManagedSetting, ProxyHost, User
from app.services import bot_access
from app.services import managed_settings as svc
from app.services.bot_access import require_bot_access

MANAGED_DATA = {
    "username": "external_bot",
    "title": "External bot",
    "bot_url": "https://t.me/external_bot",
    "web_url": "panel.example.com",
    "sub_support_url": "https://t.me/support",
    "sub_subscription_domain": "sub.example.com",
}


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(
        engine,
        tables=[
            Bot.__table__,
            BotSettings.__table__,
            ManagedSetting.__table__,
            User.__table__,
            ProxyHost.__table__,
            BotAccessRevokedSource.__table__,
        ],
    )
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()


def push(db, *, access_token: str | None = None, rotation_id: str | None = None):
    return svc.apply_managed_bot_push(
        db,
        svc.BOT_SETTINGS_KEY,
        2484,
        data=MANAGED_DATA,
        version="v1",
        source="telegram",
        access_token=access_token,
        rotation_id=rotation_id,
    )


def test_managed_push_hashes_access_token_without_storing_plaintext(db):
    state = push(db, access_token="secret-token")

    bot = db.query(Bot).filter(Bot.source_bot_id == 2484).one()
    settings = db.query(BotSettings).filter(BotSettings.bot_id == bot.id).one()
    assert bot.api_token_hash == hashlib.sha256(b"secret-token").hexdigest()
    assert "secret-token" not in json.dumps(settings.data)
    assert "secret-token" not in json.dumps(state, default=str)

    push(db)
    db.refresh(bot)
    assert bot.api_token_hash == hashlib.sha256(b"secret-token").hexdigest()

    push(db, access_token="")
    db.refresh(bot)
    assert bot.api_token_hash == hashlib.sha256(b"secret-token").hexdigest()


def authenticate(db, token):
    return require_bot_access(HTTPAuthorizationCredentials(scheme="Bearer", credentials=token), db)


@pytest.fixture
def client(db):
    spec = importlib.util.spec_from_file_location(
        "rotation_bot_access_router", pathlib.Path(__file__).parents[1] / "app/routers/bot_access.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    app = FastAPI()
    app.include_router(module.router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[bot_access.mutation_session_factory] = lambda: lambda: nullcontext(db)
    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize("failure", ["not_found", "validation", "server_error"])
def test_authenticated_pending_bearer_promotes_even_when_endpoint_fails(client, db, monkeypatch, failure):
    push(db, access_token="active-token")
    push(db, access_token="pending-token", rotation_id="rotation-1")
    headers = {"Authorization": "Bearer pending-token"}

    with monkeypatch.context() as patch:
        if failure == "not_found":
            response = client.get("/api/bot-access/users/missing", headers=headers)
            assert response.status_code == 404
        elif failure == "validation":
            response = client.post("/api/bot-access/users", headers=headers, json={})
            assert response.status_code == 422
        else:

            def fail(*args):
                raise RuntimeError("endpoint failed")

            patch.setattr(bot_access, "list_users", fail)
            response = client.get("/api/bot-access/users", headers=headers)
            assert response.status_code == 500

    bot = db.query(Bot).one()
    db.refresh(bot)
    assert bot.api_token_hash == hashlib.sha256(b"pending-token").hexdigest()
    assert bot.api_token_pending_hash is None
    assert bot.api_token_rotation_id is None
    assert bot.api_token_pending_expires_at is None
    assert client.get("/api/bot-access/users", headers={"Authorization": "Bearer active-token"}).status_code == 401
    assert client.get("/api/bot-access/users", headers=headers).status_code == 200
    assert client.get("/api/bot-access/users", headers={"Authorization": "Bearer active-token"}).status_code == 401


def test_pending_expires_while_waiting_for_promotion_lock(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'lock-expiration.sqlite3'}")
    Base.metadata.create_all(
        engine,
        tables=[
            Bot.__table__,
            BotSettings.__table__,
            ManagedSetting.__table__,
            User.__table__,
            ProxyHost.__table__,
            BotAccessRevokedSource.__table__,
        ],
    )
    sessions = sessionmaker(bind=engine)
    with sessions() as session:
        push(session, access_token="active-token")
        push(session, access_token="pending-token", rotation_id="rotation-1")
        expires_at = session.query(Bot).one().api_token_pending_expires_at

    class Clock(datetime):
        current = expires_at - timedelta(seconds=1)

        @classmethod
        def utcnow(cls):
            return cls.current

    monkeypatch.setattr(bot_access, "datetime", Clock)
    waiting = Event()
    release = Event()

    def wait_for_lock(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE bots SET") or ("FROM bots" in statement and "WHERE bots.id =" in statement):
            waiting.set()
            assert release.wait(timeout=10)

    event.listen(engine, "before_cursor_execute", wait_for_lock)

    def request():
        with sessions() as session:
            return authenticate(session, "pending-token").id

    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            result = executor.submit(request)
            try:
                assert waiting.wait(timeout=10)
                Clock.current = expires_at + timedelta(seconds=1)
            finally:
                release.set()
            with pytest.raises(HTTPException) as exc:
                result.result(timeout=15)
            assert exc.value.status_code == 401
        with sessions() as session:
            assert session.query(Bot).one().api_token_hash == hashlib.sha256(b"active-token").hexdigest()
    finally:
        release.set()
        event.remove(engine, "before_cursor_execute", wait_for_lock)
        engine.dispose()


def test_rotation_preserves_active_until_pending_bearer_promotes_it(db):
    push(db, access_token="active-token")
    bot = db.query(Bot).one()
    active_hash = bot.api_token_hash
    push(db, access_token="pending-token", rotation_id="rotation-1")
    db.refresh(bot)

    assert bot.api_token_hash == active_hash
    assert bot.api_token_pending_hash == hashlib.sha256(b"pending-token").hexdigest()
    assert bot.api_token_rotation_id == "rotation-1"
    assert datetime.utcnow() + timedelta(minutes=14) < bot.api_token_pending_expires_at
    assert bot.api_token_pending_expires_at <= datetime.utcnow() + timedelta(minutes=15)
    assert authenticate(db, "active-token").id == bot.id
    assert bot.api_token_pending_hash is not None

    assert authenticate(db, "pending-token").id == bot.id
    db.refresh(bot)
    assert bot.api_token_hash == hashlib.sha256(b"pending-token").hexdigest()
    assert bot.api_token_pending_hash is None
    assert bot.api_token_rotation_id is None
    assert bot.api_token_pending_expires_at is None
    assert authenticate(db, "pending-token").id == bot.id
    with pytest.raises(HTTPException) as exc:
        authenticate(db, "active-token")
    assert exc.value.status_code == 401


def test_pending_retry_and_ordinary_push_preserve_candidate_and_expiration(db):
    push(db, access_token="active-token")
    push(db, access_token="pending-token", rotation_id="rotation-1")
    bot = db.query(Bot).one()
    original = (bot.api_token_hash, bot.api_token_pending_hash, bot.api_token_pending_expires_at)

    push(db, access_token="pending-token", rotation_id="rotation-1")
    push(db)
    push(db, access_token="")
    db.refresh(bot)

    assert (bot.api_token_hash, bot.api_token_pending_hash, bot.api_token_pending_expires_at) == original
    assert bot.api_token_rotation_id == "rotation-1"


@pytest.mark.parametrize("token, rotation_id", [("other-token", "rotation-2"), ("other-token", "rotation-1")])
def test_unexpired_pending_rejects_another_rotation_or_candidate(db, token, rotation_id):
    push(db, access_token="active-token")
    push(db, access_token="pending-token", rotation_id="rotation-1")

    with pytest.raises(svc.ManagedBotConflictError, match="bot_access_rotation_pending"):
        push(db, access_token=token, rotation_id=rotation_id)
    db.rollback()
    bot = db.query(Bot).one()
    assert bot.api_token_hash == hashlib.sha256(b"active-token").hexdigest()
    assert bot.api_token_pending_hash == hashlib.sha256(b"pending-token").hexdigest()


def test_rotation_requires_id_but_initial_issuance_does_not(db):
    push(db, access_token="active-token")
    with pytest.raises(svc.ManagedBotConflictError, match="bot_access_rotation_id_required"):
        push(db, access_token="pending-token")


def test_initial_token_delivery_can_be_retried_without_rotation_id(db):
    push(db, access_token="active-token")
    bot = db.query(Bot).one()
    original = (bot.api_token_hash, bot.api_token_pending_hash, bot.api_token_pending_expires_at)

    push(db, access_token="active-token")
    db.refresh(bot)

    assert (bot.api_token_hash, bot.api_token_pending_hash, bot.api_token_pending_expires_at) == original


def test_expired_pending_cannot_authenticate_and_can_be_replaced(db):
    push(db, access_token="active-token")
    push(db, access_token="pending-token", rotation_id="rotation-1")
    bot = db.query(Bot).one()
    bot.api_token_pending_expires_at = datetime.utcnow() - timedelta(seconds=1)
    db.commit()

    with pytest.raises(HTTPException) as exc:
        authenticate(db, "pending-token")
    assert exc.value.status_code == 401
    assert authenticate(db, "active-token").id == bot.id
    push(db, access_token="replacement-token", rotation_id="rotation-2")
    db.refresh(bot)
    assert bot.api_token_hash == hashlib.sha256(b"active-token").hexdigest()
    assert bot.api_token_pending_hash == hashlib.sha256(b"replacement-token").hexdigest()
    assert bot.api_token_rotation_id == "rotation-2"


def test_expired_pending_retry_preserves_its_original_expiration(db):
    push(db, access_token="active-token")
    push(db, access_token="pending-token", rotation_id="rotation-1")
    bot = db.query(Bot).one()
    expired_at = datetime.utcnow() - timedelta(seconds=1)
    bot.api_token_pending_expires_at = expired_at
    db.commit()

    push(db, access_token="pending-token", rotation_id="rotation-1")
    db.refresh(bot)

    assert bot.api_token_pending_expires_at == expired_at


def test_managed_push_rejects_access_token_owned_by_another_bot(db):
    push(db, access_token="shared-token", rotation_id="same-token-retry")
    first_bot = db.query(Bot).filter(Bot.source_bot_id == 2484).one()
    original_hash = first_bot.api_token_hash

    push(db, access_token="shared-token", rotation_id="same-token-retry")

    second_bot_data = {
        **MANAGED_DATA,
        "username": "second_external_bot",
        "title": "Second external bot",
    }
    with pytest.raises(svc.ManagedBotConflictError, match="bot_access_token_conflict"):
        svc.apply_managed_bot_push(
            db,
            svc.BOT_SETTINGS_KEY,
            2485,
            data=second_bot_data,
            version="v1",
            source="telegram",
            access_token="shared-token",
        )

    db.refresh(first_bot)
    assert first_bot.api_token_hash == original_hash


def test_pending_token_cannot_be_issued_to_another_bot(db):
    push(db, access_token="active-token")
    push(db, access_token="pending-token", rotation_id="rotation-1")

    with pytest.raises(svc.ManagedBotConflictError, match="bot_access_token_conflict"):
        svc.apply_managed_bot_push(
            db,
            svc.BOT_SETTINGS_KEY,
            2485,
            data={**MANAGED_DATA, "username": "second_bot"},
            version="v1",
            source="telegram",
            access_token="pending-token",
        )


def test_concurrent_pending_bearers_both_authenticate_and_promote_once(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'rotation.sqlite3'}")
    Base.metadata.create_all(
        engine,
        tables=[
            Bot.__table__,
            BotSettings.__table__,
            ManagedSetting.__table__,
            User.__table__,
            ProxyHost.__table__,
            BotAccessRevokedSource.__table__,
        ],
    )
    sessions = sessionmaker(bind=engine)
    with sessions() as session:
        push(session, access_token="active-token")
        push(session, access_token="pending-token", rotation_id="rotation-1")

    ready = Barrier(2)

    def synchronize_promotions(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE bots SET"):
            ready.wait(timeout=10)

    event.listen(engine, "before_cursor_execute", synchronize_promotions)

    def request():
        with sessions() as session:
            return authenticate(session, "pending-token").id

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            requests = [executor.submit(request) for _ in range(2)]
            bot_ids = [request.result(timeout=15) for request in requests]
        assert bot_ids[0] == bot_ids[1]
        event.remove(engine, "before_cursor_execute", synchronize_promotions)
        with sessions() as session:
            bot = session.query(Bot).one()
            assert bot.api_token_hash == hashlib.sha256(b"pending-token").hexdigest()
            assert bot.api_token_pending_hash is None
            with pytest.raises(HTTPException) as exc:
                authenticate(session, "active-token")
            assert exc.value.status_code == 401
    finally:
        if event.contains(engine, "before_cursor_execute", synchronize_promotions):
            event.remove(engine, "before_cursor_execute", synchronize_promotions)
        engine.dispose()
