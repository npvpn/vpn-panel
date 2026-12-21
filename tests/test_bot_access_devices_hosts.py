"""Устройства и имена локаций стороннего бота."""

from __future__ import annotations

import hashlib
import importlib.util
import pathlib
import sys
import types
from datetime import datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

_share_stub = types.ModuleType("app.subscription.share")
_share_stub.generate_v2ray_links = lambda *args, **kwargs: []
sys.modules.setdefault("app.subscription.share", _share_stub)

from app.db import get_db  # noqa: E402
from app.db.base import Base  # noqa: E402
from app.db.models import Bot, ProxyHost, ProxyInbound, User, UserDevice  # noqa: E402
from app.models.user import UserStatus  # noqa: E402
from app.services import bot_access

_ROOT = pathlib.Path(__file__).parent.parent
_ROUTER_SPEC = importlib.util.spec_from_file_location(
    "bot_access_devices_router_under_test",
    _ROOT / "app/routers/bot_access.py",
)
bot_access_router = importlib.util.module_from_spec(_ROUTER_SPEC)
assert _ROUTER_SPEC.loader is not None
_ROUTER_SPEC.loader.exec_module(bot_access_router)

TOKEN = "external-token-a"
OTHER_TOKEN = "external-token-b"
SEEN = datetime(2026, 12, 3, 5, 0, 0)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@pytest.fixture
def db(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'devices.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    bot = Bot(username="bot_a", api_token_hash=_hash(TOKEN))
    other = Bot(username="bot_b", api_token_hash=_hash(OTHER_TOKEN))
    session.add_all([bot, other])
    session.flush()
    inbound = ProxyInbound(tag="VLESS")
    session.add(inbound)
    session.flush()
    own_user = User(username="own_user", bot=bot, status=UserStatus.active, subscription_token="own-sub")
    foreign_user = User(
        username="foreign_user",
        bot=other,
        status=UserStatus.active,
        subscription_token="foreign-sub",
    )
    session.add_all([own_user, foreign_user])
    session.flush()
    own_device = UserDevice(
        user=own_user,
        hwid="phone",
        device_model="Pixel",
        device_os="android",
        ver_os="14",
        status="active",
        last_seen=SEEN,
        last_ip="203.0.113.8",
    )
    foreign_device = UserDevice(
        user=foreign_user,
        hwid="laptop",
        device_model="ThinkPad",
        status="active",
        last_seen=SEEN,
    )
    visible = ProxyHost(remark="Нидерланды", address="203.0.113.1", inbound=inbound, bots=[bot], order=2)
    earlier = ProxyHost(remark="Германия", address="203.0.113.2", inbound=inbound, bots=[bot], order=1)
    foreign = ProxyHost(remark="Чужая", address="203.0.113.3", inbound=inbound, bots=[other], order=0)
    hidden = ProxyHost(
        remark="Скрытая",
        address="203.0.113.4",
        inbound=inbound,
        bots=[bot],
        is_hidden=True,
        order=3,
    )
    disabled = ProxyHost(
        remark="Выключенная",
        address="203.0.113.5",
        inbound=inbound,
        bots=[bot],
        is_disabled=True,
        order=4,
    )
    placeholder = ProxyHost(
        remark="Заглушка",
        address="203.0.113.6",
        inbound=inbound,
        bots=[bot],
        is_placeholder=True,
        order=5,
    )
    session.add_all([own_device, foreign_device, visible, earlier, foreign, hidden, disabled, placeholder])
    session.commit()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture
def client(db):
    app = FastAPI()
    app.include_router(bot_access_router.router)
    factory = sessionmaker(bind=db.get_bind())

    def request_db():
        with factory() as session:
            yield session

    app.dependency_overrides[get_db] = request_db
    app.dependency_overrides[bot_access.mutation_session_factory] = lambda: factory
    return TestClient(app)


def _auth(token: str = TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_list_devices_returns_identity_fields(client):
    response = client.get("/api/bot-access/users/own_user/devices", headers=_auth())

    assert response.status_code == 200
    body = response.json()
    assert len(body) == 1
    assert body[0]["device_model"] == "Pixel"
    assert body[0]["device_os"] == "android"
    assert body[0]["ver_os"] == "14"
    assert body[0]["status"] == "active"
    assert body[0]["last_ip"] == "203.0.113.8"
    assert "id" in body[0]
    assert "last_seen" in body[0]
    assert "203.0.113.1" not in response.text


@pytest.mark.parametrize("device_status", ["active", "limited"])
def test_delete_device_unlinks_and_is_idempotent(client, db, device_status):
    """Scoped DELETE сохраняет запись в списке и отметку времени при повторе."""
    device = db.query(UserDevice).filter_by(hwid="phone").one()
    device.status = device_status
    db.commit()
    path = "/api/bot-access/users/own_user/devices"
    original = client.get(path, headers=_auth()).json()[0]
    assert original["status"] == device_status

    deleted = client.delete(f"{path}/{device.id}", headers=_auth())
    assert deleted.status_code == 200
    unlinked_devices = client.get(path, headers=_auth()).json()
    assert len(unlinked_devices) == 1
    unlinked = unlinked_devices[0]
    assert unlinked == {**original, "status": "unlinked", "last_seen": unlinked["last_seen"]}
    assert unlinked["last_seen"] != original["last_seen"]
    with sessionmaker(bind=db.get_bind())() as fresh:
        assert fresh.query(UserDevice).filter_by(hwid="phone").one().status == "unlinked"

    again = client.delete(f"{path}/{device.id}", headers=_auth())
    assert again.status_code == 200
    assert client.get(path, headers=_auth()).json() == [unlinked]


def test_foreign_device_is_404(client, db):
    foreign_id = db.query(UserDevice).filter(UserDevice.hwid == "laptop").one().id

    missing_user = client.get("/api/bot-access/users/foreign_user/devices", headers=_auth())
    missing_device = client.delete(
        f"/api/bot-access/users/own_user/devices/{foreign_id}",
        headers=_auth(),
    )

    assert missing_user.status_code == 404
    assert missing_device.status_code == 404
    assert db.query(UserDevice).filter(UserDevice.id == foreign_id).one()


def test_device_create_and_update_are_not_available(client):
    assert client.post("/api/bot-access/users/own_user/devices", headers=_auth(), json={}).status_code == 405
    assert client.put("/api/bot-access/users/own_user/devices/1", headers=_auth(), json={}).status_code == 405


def test_hosts_are_visible_remarks_only(client):
    response = client.get("/api/bot-access/hosts", headers=_auth())

    assert response.status_code == 200
    assert response.json() == [{"remark": "Германия"}, {"remark": "Нидерланды"}]
    assert "203.0.113" not in response.text
    assert "bot_a" not in response.text
    assert "Чужая" not in response.text
