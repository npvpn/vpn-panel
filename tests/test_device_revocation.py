"""Отзыв и реактивация HWID через API панели и страницу подписки."""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

SEEN = datetime(2026, 12, 3, 5)
SECRET = "test-subscription-secret"
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def routes(monkeypatch):
    # Маршруты отзыва не зависят от конфигов Xray.
    share = MagicMock()
    share.__name__ = "app.subscription.share"
    monkeypatch.setitem(sys.modules, "app.subscription.share", share)
    monkeypatch.setitem(sys.modules, "app.utils.report", MagicMock())
    modules = []
    for name in ("user", "subscription"):
        spec = importlib.util.spec_from_file_location(f"device_revocation_{name}", ROOT / f"app/routers/{name}.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        modules.append(module)
    return modules


@pytest.fixture
def db(routes, tmp_path):
    from app.db.base import Base
    from app.db.models import User, UserDevice

    engine = create_engine(f"sqlite:///{tmp_path / 'devices.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    with Session(engine, autoflush=False) as session:
        owner = User(username="owner", created_at=SEEN, device_limit=1)
        foreign = User(username="foreign", created_at=SEEN)
        session.add_all(
            [
                UserDevice(
                    user=owner,
                    hwid="phone",
                    device_os="Android",
                    ver_os="14",
                    user_agent="Happ/1.0",
                    device_model="Pixel",
                    last_ip="203.0.113.8",
                    first_seen=SEEN,
                    last_seen=SEEN,
                ),
                UserDevice(user=foreign, hwid="laptop", first_seen=SEEN, last_seen=SEEN),
            ]
        )
        session.commit()
        yield session
    engine.dispose()


@pytest.fixture
def client(routes, db, monkeypatch):
    from app.db import get_db
    from app.models.admin import Admin
    from app.utils import jwt

    user, sub = routes
    monkeypatch.setattr(jwt, "get_secret_key", lambda: SECRET)
    monkeypatch.setattr(jwt, "get_subscription_secret_keys", lambda: [SECRET])
    monkeypatch.setattr(user, "resolve_bot_settings", lambda _user: {"sub_device_limit_hard_mode": True})
    app = FastAPI()
    app.include_router(user.router)
    app.include_router(sub.router)

    def request_db():
        with Session(db.get_bind(), autoflush=False) as session:
            yield session

    app.dependency_overrides[get_db] = request_db
    app.dependency_overrides[Admin.get_current] = lambda: Admin(username="sudo", is_sudo=True)
    return TestClient(app)


def _device(db, hwid="phone"):
    from app.db.models import UserDevice

    return db.query(UserDevice).filter_by(hwid=hwid).one()


def _device_response(device):
    from app.models.user import UserDeviceResponse

    return UserDeviceResponse.model_validate(device).model_dump(mode="json")


def _revoke_path(channel, device_id):
    from app.utils.jwt import create_subscription_token

    if channel == "api":
        return "DELETE", f"/api/user/owner/devices/{device_id}", 200
    token = create_subscription_token("owner")
    return channel, f"/sub/{token}/devices/{device_id}/revoke", 204


@pytest.mark.parametrize("channel", ["api", "GET", "POST"])
@pytest.mark.parametrize("device_status", ["active", "limited"])
def test_revoke_preserves_metadata_and_repeat_timestamp(client, db, channel, device_status):
    """Все каналы сохраняют HWID и метаданные, а повтор сохраняет время отзыва."""
    device = _device(db)
    device.status = device_status
    db.commit()
    original = _device_response(device)
    method, path, status_code = _revoke_path(channel, device.id)

    response = client.request(method, path)

    assert response.status_code == status_code
    if channel == "api":
        assert response.json() == {"detail": "Device successfully deleted"}
    with Session(db.get_bind()) as fresh:
        revoked = _device_response(_device(fresh))
    assert revoked == {**original, "status": "revoked", "last_seen": revoked["last_seen"]}
    assert revoked["last_seen"] != original["last_seen"]
    assert client.request(method, path).status_code == status_code
    with Session(db.get_bind()) as fresh:
        assert _device_response(_device(fresh)) == revoked


@pytest.mark.parametrize("channel", ["api", "POST"])
def test_revoke_rejects_another_users_device(client, db, channel):
    """По ID нельзя отозвать устройство другого пользователя."""
    device = _device(db, "laptop")
    method, path, _ = _revoke_path(channel, device.id)

    assert client.request(method, path).status_code == 404
    assert device.status == "active"


def test_add_reactivates_revoked_hwid_under_limit(client, db):
    """Ручной POST возвращает ту же запись, меняя только переданные метаданные."""
    device = _device(db)
    device.status = "revoked"
    db.commit()
    original = _device_response(device)

    response = client.post("/api/user/owner/devices", json={"hwid": "phone", "device_model": "Pixel 2"})

    assert response.status_code == 200
    restored = response.json()
    assert restored == {**original, "status": "active", "device_model": "Pixel 2", "last_seen": restored["last_seen"]}
    with Session(db.get_bind()) as fresh:
        assert _device_response(_device(fresh)) == restored


@pytest.mark.parametrize("device_status", ["active", "limited"])
def test_add_duplicate_at_hard_limit_remains_conflict(client, db, device_status):
    """POST уже привязанного HWID остаётся 409, включая достигнутый лимит."""
    device = _device(db)
    device.status = device_status
    db.commit()
    original = _device_response(device)

    response = client.post("/api/user/owner/devices", json={"hwid": "phone", "device_model": "Changed"})

    assert response.status_code == 409
    assert _device_response(device) == original


def test_add_revoked_device_at_hard_limit_is_forbidden(client, db):
    """Доступность повторной привязки через POST зависит от свободного места."""
    from app.db.models import UserDevice

    device = _device(db)
    device.status = "revoked"
    db.add(UserDevice(user_id=device.user_id, hwid="other", status="limited"))
    db.commit()
    original = _device_response(device)

    response = client.post("/api/user/owner/devices", json={"hwid": "phone"})

    assert response.status_code == 403
    assert _device_response(device) == original


def test_page_lists_limited_with_active_and_excludes_revoked(client, db, monkeypatch):
    """Страница передаёт ограниченное устройство в список управления."""
    from app.db.models import UserDevice
    from app.subscription import page

    monkeypatch.setattr(page.UserResponse, "model_validate", classmethod(lambda _cls, obj: obj))

    device = _device(db)
    limited = UserDevice(user_id=device.user_id, hwid="other", status="limited")
    revoked = UserDevice(user_id=device.user_id, hwid="past", status="revoked")
    db.add_all([limited, revoked])
    db.commit()

    context = page.build_subscription_page_context(db, device.user, "token")

    assert {item.id for item in context["devices"]} == {device.id, limited.id}
    assert {item["id"] for item in json.loads(context["devices_json"])} == {device.id, limited.id}


@pytest.mark.parametrize("channel", ["api", "GET", "POST"])
@pytest.mark.parametrize("device_status", ["active", "limited"])
def test_revoke_commit_failure_does_not_persist(client, db, monkeypatch, channel, device_status):
    device = _device(db)
    device.status = device_status
    db.commit()
    method, path, _ = _revoke_path(channel, device.id)

    def fail_commit(self):
        raise RuntimeError("commit failed")

    monkeypatch.setattr(Session, "commit", fail_commit)
    with pytest.raises(RuntimeError, match="commit failed"):
        client.request(method, path)
    with Session(db.get_bind()) as fresh:
        assert _device(fresh).status == device_status


@pytest.mark.parametrize("hard", [True, False])
@pytest.mark.parametrize("reactivate", [True, False])
def test_add_at_full_limit_respects_hard_mode(client, db, routes, monkeypatch, hard, reactivate):
    from app.db.models import UserDevice

    device = _device(db)
    device.status = "revoked" if reactivate else "active"
    if reactivate:
        db.add(UserDevice(user_id=device.user_id, hwid="other", status="active"))
    db.commit()
    original = _device_response(device)
    monkeypatch.setattr(routes[0], "resolve_bot_settings", lambda _user: {"sub_device_limit_hard_mode": hard})
    hwid = "phone" if reactivate else "new"
    response = client.post("/api/user/owner/devices", json={"hwid": hwid})
    assert response.status_code == (403 if hard else 200)
    with Session(db.get_bind()) as fresh:
        result = fresh.query(UserDevice).filter_by(hwid=hwid).one_or_none()
        if hard:
            assert (_device_response(result) if result else None) == (original if reactivate else None)
        else:
            assert result.status == "active"
            if reactivate:
                assert result.id == original["id"]
                assert _device_response(result)["first_seen"] == original["first_seen"]
                assert result.device_model == original["device_model"]


@pytest.mark.parametrize("channel", ["api", "GET", "POST"])
def test_revoke_succeeds_when_device_refresh_fails(client, db, monkeypatch, channel):
    """После успешного сохранения отзыв не зависит от повторного чтения устройства."""
    from app.db.models import UserDevice

    method, path, status_code = _revoke_path(channel, _device(db).id)
    original_refresh = Session.refresh

    def fail_device_refresh(self, instance, *args, **kwargs):
        if isinstance(instance, UserDevice):
            raise RuntimeError("device refresh failed")
        return original_refresh(self, instance, *args, **kwargs)

    monkeypatch.setattr(Session, "refresh", fail_device_refresh)
    assert client.request(method, path).status_code == status_code
    with Session(db.get_bind()) as fresh:
        assert _device(fresh).status == "revoked"
