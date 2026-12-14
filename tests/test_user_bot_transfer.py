from __future__ import annotations

import importlib.util
import sys
from collections import defaultdict
from pathlib import Path
from types import ModuleType, SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

share = ModuleType("app.subscription.share")
share.generate_v2ray_links = lambda *args, **kwargs: []
sys.modules.setdefault(share.__name__, share)

from app import xray
from app.db import get_db
from app.db.base import Base
from app.db.models import Admin, Bot, BotSettings, Proxy, ProxyHost, ProxyInbound, User
from app.models.proxy import ProxySettings, ProxyTypes
from app.models.user import UserStatus
from app.subscription.host_candidates import prepare_candidates
from app.utils import jwt

spec = importlib.util.spec_from_file_location(
    "user_transfer_router", Path(__file__).parents[1] / "app/routers/user_transfer.py"
)
assert spec is not None and spec.loader is not None
routes = importlib.util.module_from_spec(spec)
spec.loader.exec_module(routes)


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'panel.sqlite'}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        source = Bot(username="old_bot", settings=BotSettings(data={"sub_subscription_domain": "old.example.test"}))
        target = Bot(username="new_bot", settings=BotSettings(data={"sub_subscription_domain": "new.example.test"}))
        session.add_all([source, target])
        session.add_all(
            [
                User(username="100_1", status=UserStatus.active, bot=source, subscription_token="original-token"),
                User(username="100_2", status=UserStatus.active, bot=target, subscription_token="existing-token"),
            ]
        )
        session.commit()
        yield session
    engine.dispose()


def test_batch_transfer_preserves_exact_url_and_record_on_retry(db):
    user = db.query(User).filter_by(username="100_1").one()
    issued = user.subscription_url
    assert issued.startswith("https://old.example.test/")
    operation = routes.BotUserTransfer(
        operation_id=uuid4(),
        source_username="old_bot",
        target_username="new_bot",
        users={"100_1": True},
    )
    for _ in range(2):
        assert routes.transfer_user_bot(operation, db, SimpleNamespace(username="sudo")) == {"usernames": ["100_1"]}
        assert user.bot.username == "new_bot"
        assert user.subscription_url == issued
        assert user.subscription_token == "original-token"


def test_batch_conflict_does_not_change_any_vpn_record(db):
    operation = routes.BotUserTransfer(
        operation_id=uuid4(),
        source_username="old_bot",
        target_username="new_bot",
        users={"100_1": True, "100_2": True},
    )
    with pytest.raises(HTTPException) as exc:
        routes.transfer_user_bot(operation, db, SimpleNamespace(username="sudo"))
    assert exc.value.status_code == 409
    assert db.query(User).filter_by(username="100_1").one().bot.username == "old_bot"


@pytest.mark.parametrize("target_admin_username", [None, "target_admin"])
def test_transfer_replaces_previous_admin_and_preserves_stored_username(db, target_admin_username):
    user = db.query(User).filter_by(username="100_1").one()
    user.username = "Alice"
    user.admin = Admin(username="source_admin", hashed_password="unused")
    db.add(Admin(username="target_admin", hashed_password="unused"))
    db.commit()
    operation = routes.BotUserTransfer(
        operation_id=uuid4(),
        source_username="old_bot",
        target_username="new_bot",
        target_admin_username=target_admin_username,
        users={"alice": True},
    )

    assert routes.transfer_user_bot(operation, db, SimpleNamespace(username="sudo")) == {"usernames": ["Alice"]}
    assert (user.admin.username if user.admin else None) == target_admin_username


def test_transfer_endpoint_requires_sudo(db, monkeypatch):
    monkeypatch.setattr(jwt, "get_secret_key", lambda: "test-key-with-at-least-thirty-two-bytes")
    monkeypatch.setattr("app.models.admin.SUDOERS", {"sudo"})
    db.add(Admin(username="personal", hashed_password="unused"))
    db.commit()
    app = FastAPI()
    app.include_router(routes.router)

    def test_db():
        with Session(db.get_bind()) as session:
            yield session

    app.dependency_overrides[get_db] = test_db
    body = {
        "operation_id": str(uuid4()),
        "source_username": "old_bot",
        "target_username": "new_bot",
        "users": {"100_1": True},
    }
    client = TestClient(app)
    assert client.post("/api/users/transfer-bot", json=body).status_code == 401
    for login, is_sudo, expected in [("personal", False, 403), ("sudo", True, 200)]:
        token = jwt.create_admin_token(login, is_sudo)
        response = client.post("/api/users/transfer-bot", json=body, headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == expected


@pytest.mark.parametrize("same_operation", [False, True])
def test_sqlite_stale_transfer_cannot_overwrite_committed_owner(db, same_operation):
    db.add(Bot(username="other_bot"))
    db.commit()
    engine = db.get_bind()
    operation_id = uuid4()
    our_operation = routes.BotUserTransfer(
        operation_id=operation_id, source_username="old_bot", target_username="new_bot", users={"100_1": True}
    )
    other_operation = (
        our_operation
        if same_operation
        else our_operation.model_copy(update={"operation_id": uuid4(), "target_username": "other_bot"})
    )
    actor = SimpleNamespace(username="sudo")
    interleaved = False

    def before_update(connection, cursor, statement, parameters, context, executemany):
        nonlocal interleaved
        if statement.startswith("UPDATE users SET") and not interleaved:
            interleaved = True
            with Session(engine) as winner:
                routes.transfer_user_bot(other_operation, winner, actor)

    event.listen(engine, "before_cursor_execute", before_update)
    try:
        if same_operation:
            assert routes.transfer_user_bot(our_operation, db, actor) == {"usernames": ["100_1"]}
        else:
            with pytest.raises(HTTPException) as exc:
                routes.transfer_user_bot(our_operation, db, actor)
            assert exc.value.status_code == 409
    finally:
        event.remove(engine, "before_cursor_execute", before_update)
    assert interleaved
    user = db.query(User).filter_by(username="100_1").one()
    assert user.bot.username == other_operation.target_username
    assert user.subscription_bot_transfer_id == str(other_operation.operation_id)


def test_transfer_keeps_host_assignments_and_uses_target_bot_hosts(db, monkeypatch):
    user = db.query(User).filter_by(username="100_1").one()
    source = user.bot
    target = db.query(Bot).filter_by(username="new_bot").one()
    source_inbound = ProxyInbound(tag="source-inbound")
    target_inbound = ProxyInbound(tag="target-inbound")
    source_host = ProxyHost(remark="Source", address="source.example.test", inbound=source_inbound, bots=[source])
    target_host = ProxyHost(remark="Target", address="target.example.test", inbound=target_inbound, bots=[target])
    disabled_host = ProxyHost(
        remark="Disabled", address="disabled.example.test", inbound=target_inbound, bots=[target], is_disabled=True
    )
    user.proxies.append(Proxy(type=ProxyTypes.VLESS, settings={"id": str(uuid4())}))
    db.add_all([source_host, target_host, disabled_host])
    db.commit()
    inbounds_by_tag = {
        inbound.tag: {"tag": inbound.tag, "network": "tcp", "port": 443, "tls": "tls", "host": [], "sni": []}
        for inbound in (source_inbound, target_inbound)
    }
    monkeypatch.setattr(
        xray,
        "config",
        SimpleNamespace(inbounds_by_protocol={ProxyTypes.VLESS: list(inbounds_by_tag.values())}),
        raising=False,
    )
    hosts_by_tag = defaultdict(list)
    for host in (source_host, target_host, disabled_host):
        hosts_by_tag[host.inbound_tag].append(
            {
                "id": host.id,
                "remark": host.remark,
                "address": [host.address],
                "bot_usernames": host.bot_usernames,
                "is_disabled": host.is_disabled,
                **dict.fromkeys(
                    (
                        "port",
                        "path",
                        "sni",
                        "host",
                        "tls",
                        "alpn",
                        "fingerprint",
                        "allowinsecure",
                        "mux_enable",
                        "fragment_setting",
                        "noise_setting",
                        "random_user_agent",
                        "xhttp_extra",
                    )
                ),
            }
        )

    def subscription_addresses():
        candidates = prepare_candidates(
            user.inbounds,
            {proxy.type: ProxySettings.from_dict(proxy.type, proxy.settings) for proxy in user.proxies},
            defaultdict(str, BOT_USERNAME=user.bot_username),
            inbounds_by_tag=inbounds_by_tag,
            hosts_by_tag=hosts_by_tag,
            is_json=False,
            template_for=lambda _: {},
            panel_bot_count=2,
        )
        return [candidate["address"] for candidate in candidates]

    issued = user.subscription_url
    assert subscription_addresses() == [source_host.address]
    operation = routes.BotUserTransfer(
        operation_id=uuid4(),
        source_username=source.username,
        target_username=target.username,
        users={user.username: True},
    )

    routes.transfer_user_bot(operation, db, SimpleNamespace(username="sudo"))

    assert user.subscription_url == issued
    assert source_host.bot_usernames == ["old_bot"]
    assert target_host.bot_usernames == disabled_host.bot_usernames == ["new_bot"]
    assert subscription_addresses() == [target_host.address]
