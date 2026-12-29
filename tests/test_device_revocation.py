"""Отвязка и реактивация HWID через API панели и страницу подписки."""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime, timedelta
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
    app.dependency_overrides[sub.get_db_for_sync_handler] = request_db
    app.dependency_overrides[Admin.get_current] = lambda: Admin(username="sudo", is_sudo=True)
    return TestClient(app)


def _device(db, hwid="phone"):
    from app.db.models import UserDevice

    return db.query(UserDevice).filter_by(hwid=hwid).one()


def _device_response(device):
    from app.models.user import UserDeviceResponse

    return UserDeviceResponse.model_validate(device).model_dump(mode="json")


def _unlink_path(channel, device_id):
    from app.utils.jwt import create_subscription_token

    if channel == "api":
        return "DELETE", f"/api/user/owner/devices/{device_id}", 200
    token = create_subscription_token("owner")
    return channel, f"/sub/{token}/devices/{device_id}/revoke", 204


@pytest.mark.parametrize("channel", ["api", "GET", "POST"])
@pytest.mark.parametrize("device_status", ["active", "limited"])
def test_unlink_preserves_metadata_and_repeat_timestamp(client, db, channel, device_status):
    """Все каналы сохраняют HWID и метаданные, а повтор сохраняет время отвязки."""
    device = _device(db)
    device.status = device_status
    db.commit()
    original = _device_response(device)
    method, path, status_code = _unlink_path(channel, device.id)

    response = client.request(method, path)

    assert response.status_code == status_code
    if channel == "api":
        assert response.json() == {"detail": "Device successfully deleted"}
    with Session(db.get_bind()) as fresh:
        unlinked = _device_response(_device(fresh))
    assert unlinked == {**original, "status": "unlinked", "last_seen": unlinked["last_seen"]}
    assert unlinked["last_seen"] != original["last_seen"]
    assert client.request(method, path).status_code == status_code
    with Session(db.get_bind()) as fresh:
        assert _device_response(_device(fresh)) == unlinked


@pytest.mark.parametrize("channel", ["api", "POST"])
def test_unlink_rejects_another_users_device(client, db, channel):
    """По ID нельзя отвязать устройство другого пользователя."""
    device = _device(db, "laptop")
    method, path, _ = _unlink_path(channel, device.id)

    assert client.request(method, path).status_code == 404
    assert device.status == "active"


@pytest.mark.parametrize("device_status", ["revoked", "unlinked"])
def test_add_reactivates_hwid_under_limit(client, db, device_status):
    """Ручной POST возвращает ту же запись, меняя только переданные метаданные."""
    device = _device(db)
    from app.db import crud
    from app.db.models import UserDevice

    device.status = device_status
    device.user.device_limit = 2
    db.add(UserDevice(user_id=device.user_id, hwid="existing", status="active", first_seen=SEEN + timedelta(seconds=1)))
    db.commit()
    original = _device_response(device)

    response = client.post("/api/user/owner/devices", json={"hwid": "phone", "device_model": "Pixel 2"})

    assert response.status_code == 200
    restored = response.json()
    assert restored == {**original, "status": "active", "device_model": "Pixel 2", "last_seen": restored["last_seen"]}
    with Session(db.get_bind()) as fresh:
        phone = _device(fresh)
        assert _device_response(phone) == restored
        phone.user.device_limit = 1
        assert not crud.is_device_within_limit(fresh, phone.user, phone)
        assert crud.is_device_within_limit(fresh, phone.user, _device(fresh, "existing"))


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


@pytest.mark.parametrize("device_status", ["revoked", "unlinked"])
def test_add_hwid_when_other_device_is_limited(client, db, device_status):
    """Ограниченное устройство оставляет место для повторной привязки."""
    from app.db.models import UserDevice

    device = _device(db)
    device.status = device_status
    db.add(UserDevice(user_id=device.user_id, hwid="other", status="limited"))
    db.commit()

    response = client.post("/api/user/owner/devices", json={"hwid": "phone"})

    assert response.status_code == 200
    assert response.json()["id"] == device.id
    assert response.json()["status"] == "active"
    with Session(db.get_bind()) as fresh:
        assert _device(fresh, "other").status == "limited"


def test_disabled_page_hides_device_history_and_key(db):
    """После отключения привязка остаётся в БД, на странице показываем пустое состояние."""
    from app.db import crud
    from app.models.user import UserModify, UserStatusModify
    from app.subscription import page

    device = _device(db)
    owner = device.user
    crud.update_user(db, owner, UserModify(status=UserStatusModify.disabled))
    context = page.build_subscription_page_context(db, owner, "token")
    assert _device(db).status == "disabled"
    assert context["devices"] == []
    assert json.loads(context["devices_json"]) == []
    assert not hasattr(context["user"], "subscription_url")


def test_page_lists_current_devices_and_api_lists_all_statuses(client, db, monkeypatch):
    """Страница включает текущие привязки, API также возвращает историю."""
    from app.db.models import UserDevice
    from app.subscription import page

    monkeypatch.setattr(page.UserResponse, "model_validate", classmethod(lambda _cls, obj: obj))

    device = _device(db)
    limited = UserDevice(user_id=device.user_id, hwid="other", status="limited")
    revoked = UserDevice(user_id=device.user_id, hwid="past", status="revoked")
    unlinked = UserDevice(user_id=device.user_id, hwid="unlinked", status="unlinked")
    db.add_all([limited, revoked, unlinked])
    db.commit()

    context = page.build_subscription_page_context(db, device.user, "token")

    assert {item.id for item in context["devices"]} == {device.id, limited.id}
    assert {item["id"]: item["status"] for item in json.loads(context["devices_json"])} == {
        device.id: "active",
        limited.id: "limited",
    }
    response = client.get("/api/user/owner/devices")
    assert response.status_code == 200
    assert {item["id"]: item["status"] for item in response.json()["devices"]} == {
        device.id: "active",
        limited.id: "limited",
        revoked.id: "revoked",
        unlinked.id: "unlinked",
    }


@pytest.mark.parametrize("status", ["active", "limited"])
def test_page_devices_json_escapes_html_and_preserves_metadata(db, monkeypatch, status):
    """Метаданные устройства не могут закрыть JSON-скрипт страницы подписки."""
    from app.subscription import page

    monkeypatch.setattr(page.UserResponse, "model_validate", classmethod(lambda _cls, obj: obj))
    device = _device(db)
    metadata = '</ScRiPt><script data-probe>&"'
    device.status = status
    device.device_model = metadata
    device.device_os = metadata
    device.ver_os = metadata
    device.user_agent = metadata
    db.commit()

    payload = page.build_subscription_page_context(db, device.user, "token")["devices_json"]

    assert not any(character in payload for character in "<>&")
    assert json.loads(payload) == [
        {
            "id": device.id,
            "status": status,
            "device_model": metadata,
            "device_os": metadata,
            "ver_os": metadata,
            "user_agent": metadata,
        }
    ]


def test_subscription_info_counts_only_active_slots(client, db):
    """Запрос статуса страницы считает только занятые места."""
    from app.db.models import Proxy, UserDevice
    from app.models.proxy import ProxyTypes
    from app.utils.jwt import create_subscription_token

    device = _device(db)
    db.add_all(
        [
            UserDevice(user_id=device.user_id, hwid="limited", status="limited"),
            Proxy(
                user_id=device.user_id,
                type=ProxyTypes.VLESS,
                settings={"id": "35e4e39c-7d5c-4f4b-8b71-558e4f37ff53", "flow": ""},
            ),
        ]
    )
    db.commit()
    token = create_subscription_token("owner")

    response = client.get(f"/sub/{token}/info")

    assert response.status_code == 200
    assert response.json()["devices_used"] == 1


@pytest.mark.parametrize("channel", ["api", "GET", "POST"])
def test_unlink_keeps_previously_revoked_device(client, db, channel):
    """Отвязка сохраняет статус и данные записи после сброса подписки."""
    device = _device(db)
    device.status = "revoked"
    db.commit()
    original = _device_response(device)
    method, path, status_code = _unlink_path(channel, device.id)

    assert client.request(method, path).status_code == status_code
    with Session(db.get_bind()) as fresh:
        assert _device_response(_device(fresh)) == original


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_unlink_using_revoked_token_leaves_device_untouched(client, db, method):
    """Отозванная ссылка не меняет ни статус, ни метаданные устройства."""
    device = _device(db)
    _, path, _ = _unlink_path(method, device.id)
    device.user.sub_revoked_at = datetime.utcnow() + timedelta(days=1)
    db.commit()
    original = _device_response(device)

    assert client.request(method, path).status_code == 403
    with Session(db.get_bind()) as fresh:
        assert _device_response(_device(fresh)) == original


@pytest.mark.parametrize("channel", ["api", "GET", "POST"])
@pytest.mark.parametrize("device_status", ["active", "limited"])
def test_unlink_commit_failure_does_not_persist(client, db, monkeypatch, channel, device_status):
    """Ошибка commit передаётся вызывающему коду и сохраняет старый статус."""
    device = _device(db)
    device.status = device_status
    db.commit()
    method, path, _ = _unlink_path(channel, device.id)

    def fail_commit(self):
        raise RuntimeError("commit failed")

    monkeypatch.setattr(Session, "commit", fail_commit)
    with pytest.raises(RuntimeError, match="commit failed"):
        client.request(method, path)
    with Session(db.get_bind()) as fresh:
        assert _device(fresh).status == device_status


@pytest.mark.parametrize("hard", [True, False])
@pytest.mark.parametrize("reactivate_status", ["revoked", "unlinked", None])
def test_add_at_full_limit(client, db, routes, monkeypatch, hard, reactivate_status):
    """Ручной POST при полном лимите блокирует unlinked в обоих режимах."""
    from app.db.models import UserDevice

    device = _device(db)
    if reactivate_status is not None:
        device.status = reactivate_status
        db.add(UserDevice(user_id=device.user_id, hwid="other", status="active"))
    db.commit()
    original = _device_response(device)
    monkeypatch.setattr(routes[0], "resolve_bot_settings", lambda _user: {"sub_device_limit_hard_mode": hard})
    hwid = "phone" if reactivate_status is not None else "new"
    response = client.post("/api/user/owner/devices", json={"hwid": hwid})
    forbidden = hard or reactivate_status == "unlinked"
    assert response.status_code == (403 if forbidden else 200)
    with Session(db.get_bind()) as fresh:
        result = fresh.query(UserDevice).filter_by(hwid=hwid).one_or_none()
        if forbidden:
            assert (_device_response(result) if result else None) == (original if reactivate_status else None)
        else:
            assert result.status == "active"
            if reactivate_status is not None:
                assert result.id == original["id"]
                assert _device_response(result)["first_seen"] == original["first_seen"]
                assert result.device_model == original["device_model"]


@pytest.mark.parametrize("channel", ["api", "GET", "POST"])
def test_unlink_succeeds_when_device_refresh_fails(client, db, monkeypatch, channel):
    """После успешного сохранения отвязка не зависит от повторного чтения устройства."""
    from app.db.models import UserDevice

    method, path, status_code = _unlink_path(channel, _device(db).id)
    original_refresh = Session.refresh

    def fail_device_refresh(self, instance, *args, **kwargs):
        if isinstance(instance, UserDevice):
            raise RuntimeError("device refresh failed")
        return original_refresh(self, instance, *args, **kwargs)

    monkeypatch.setattr(Session, "refresh", fail_device_refresh)
    assert client.request(method, path).status_code == status_code
    with Session(db.get_bind()) as fresh:
        assert _device(fresh).status == "unlinked"


def _isolate_subscription_render(sub, monkeypatch):
    monkeypatch.setattr(sub, "xray", MagicMock(nodes={}, hosts={}))
    monkeypatch.setattr(sub, "resolve_bot_settings", lambda _: {})
    monkeypatch.setattr(sub, "get_panel_settings", lambda _: {})
    for name in ("build_bs_context", "build_torrent_context", "build_address_context", "resolve_announce_text"):
        monkeypatch.setattr(sub, name, lambda *_a, **_kw: None)
    monkeypatch.setattr(sub, "build_subscription_response_headers", lambda **_kw: {})


@pytest.mark.parametrize(
    ("full", "hard", "expected"), [(False, True, "active"), (True, True, "limited"), (True, False, "active")]
)
def test_new_subscription_accepts_other_client_without_hwid_after_reset(
    routes, client, db, monkeypatch, full, hard, expected
):
    """Только новый ключ позволяет сменить приложение без HWID по обычным правилам лимита."""
    from app.db import crud
    from app.db.models import Proxy, UserDevice
    from app.models.proxy import ProxyTypes
    from app.utils.jwt import create_subscription_token

    _, sub = routes
    device = _device(db)
    device.hwid = crud.UNKNOWN_DEVICE_HWID
    owner = device.user
    old = create_subscription_token("owner")
    owner.subscription_token = old
    db.add(
        Proxy(
            user_id=owner.id, type=ProxyTypes.VLESS, settings={"id": "35e4e39c-7d5c-4f4b-8b71-558e4f37ff53", "flow": ""}
        )
    )
    db.commit()
    identity = device.id, device.first_seen
    crud.revoke_user_sub(db, owner)
    new = crud.ensure_subscription_token(db, owner).subscription_token
    if full:
        db.add(UserDevice(user_id=owner.id, hwid="keeper", status="active"))
        db.commit()

    _isolate_subscription_render(sub, monkeypatch)
    monkeypatch.setattr(sub, "resolve_bot_settings", lambda _: {"sub_device_limit_hard_mode": hard})

    def show_access(db, ctx, plan):
        return sub.Response(
            "revoked"
            if ctx.is_revoked
            else "unsupported"
            if ctx.unsupported_blocks
            else "servers"
            if ctx.user.proxies
            else "stub"
        )

    monkeypatch.setattr(sub, "render_subscription", show_access)
    headers = {"user-agent": "OtherClient/2"}
    assert client.get(f"/sub/{old}/v2ray", headers=headers).text == "revoked"
    db.refresh(device)
    assert (device.status, device.user_agent) == ("revoked", "Happ/1.0")
    response = client.get(f"/sub/{new}/v2ray", headers=headers)
    assert response.text == ("stub" if expected == "limited" else "servers")
    db.refresh(device)
    assert (device.id, device.first_seen) == identity
    assert (device.status, device.user_agent) == (expected, "OtherClient/2")
    assert (device.device_os, device.ver_os, device.device_model) == (None, None, None)
    assert device.last_ip != "203.0.113.8"
    assert client.get(f"/sub/{new}/v2ray", headers={"user-agent": "Happ/1.0"}).text == "unsupported"


@pytest.mark.parametrize(
    ("legacy", "after_commit", "suffix"),
    [(legacy, False, suffix) for legacy in (False, True) for suffix in ("", "/v2ray", "/devices/{id}/revoke")]
    + [(True, True, suffix) for suffix in ("", "/v2ray")],
)
def test_reset_after_link_validation_does_not_change_devices_or_new_token(
    routes, client, db, monkeypatch, suffix, legacy, after_commit
):
    """Сброс между валидацией и записью побеждает и при ленивом заполнении токена."""
    from app.db.models import Proxy
    from app.models.proxy import ProxyTypes
    from app.utils.jwt import create_subscription_token

    _, sub = routes
    device = _device(db)
    db.add(
        Proxy(
            user_id=device.user_id,
            type=ProxyTypes.VLESS,
            settings={"id": "35e4e39c-7d5c-4f4b-8b71-558e4f37ff53", "flow": ""},
        )
    )
    token = create_subscription_token("owner")
    device.user.subscription_token = None if legacy else token
    db.commit()
    device_id = device.id
    resolve = sub.resolve_subscription_context

    def reset_link(session):
        with Session(session.get_bind()) as other:
            phone = _device(other)
            phone.user.sub_revoked_at = datetime.utcnow()
            phone.user.subscription_token = "new-generation"
            phone.status = "revoked" if not suffix.endswith("revoke") else "active"
            other.commit()

    def reset_after_validation(token, session):
        from sqlalchemy import event

        context = resolve(token, session)
        assert not context[1]
        if after_commit:
            # Сброс после заполнения токена, но до refresh ORM-записи.
            event.listen(session, "after_commit", reset_link, once=True)
        else:
            reset_link(session)
        return context

    monkeypatch.setattr(sub, "resolve_subscription_context", reset_after_validation)
    _isolate_subscription_render(sub, monkeypatch)
    monkeypatch.setattr(sub, "_update_user_sub_bg", lambda *_: pytest.fail("stale background update"))

    def render(db, ctx, plan):
        assert ctx.is_revoked and not ctx.user.proxies and not ctx.user.inbounds
        return sub.Response("revoked")

    monkeypatch.setattr(sub, "render_subscription", render)
    response = client.get(f"/sub/{token}{suffix.format(id=device_id)}", headers={"x-hwid": "phone"})
    if suffix.endswith("revoke"):
        assert response.status_code == 403
    else:
        assert (response.status_code, response.text) == (200, "revoked")
    db.expire_all()
    assert device.user.subscription_token == "new-generation"
    assert device.status == ("active" if suffix.endswith("revoke") else "revoked")


def test_limit_reduction_refresh_and_unlink_preserve_device(client, db):
    from app.db import crud
    from app.db.models import Bot, UserDevice
    from app.utils.device_metrics import collect_counts

    phone = _device(db)
    owner = phone.user
    bot = Bot(username="metrics-owner")
    db.add(bot)
    db.flush()
    owner.bot_id = bot.id
    bot_id = str(bot.id)
    owner.device_limit = 3
    db.add_all(
        [
            UserDevice(user_id=owner.id, hwid="second", first_seen=SEEN + timedelta(seconds=1)),
            UserDevice(user_id=owner.id, hwid="third", first_seen=SEEN + timedelta(seconds=2)),
        ]
    )
    db.commit()
    owner.device_limit = 2
    db.commit()
    third = _device(db, "third")
    device_id = third.id
    crud.register_user_device(db, owner, "third", None, None, None, "Happ/1.0", hard_mode=True)
    db.expire_all()
    assert _device(db, "third").status == "limited"
    assert collect_counts(db)[bot_id] == (2, 1, 1, 2)
    db.rollback()
    assert client.delete(f"/api/user/owner/devices/{device_id}").status_code == 200
    response = client.get("/api/user/owner/devices")
    assert response.status_code == 200
    assert any(d["id"] == device_id and d["status"] == "unlinked" for d in response.json()["devices"])
    db.rollback()
    crud.register_user_device(db, owner, "third", None, None, None, "Happ/1.0", hard_mode=True)
    db.expire_all()
    assert _device(db, "third").id == device_id
    assert _device(db, "third").status == "unlinked"
    assert collect_counts(db)[bot_id] == (2, 0, 0, 2)


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("suffix", ["", "/v2ray", "/devices/{id}/revoke"])
def test_disabled_after_link_validation_does_not_change_devices_or_token(
    routes, client, db, monkeypatch, suffix, legacy
):
    """Выключение до блокировки запрещает изменение устройства и заполнение токена."""
    from app.db.models import Proxy
    from app.models.proxy import ProxyTypes
    from app.models.user import UserStatus
    from app.utils.jwt import create_subscription_token

    _, sub = routes
    device = _device(db)
    db.add(
        Proxy(
            user_id=device.user_id,
            type=ProxyTypes.VLESS,
            settings={"id": "35e4e39c-7d5c-4f4b-8b71-558e4f37ff53", "flow": ""},
        )
    )
    token = create_subscription_token("owner")
    device.user.subscription_token = None if legacy else token
    db.commit()
    device_id = device.id
    before = _device_response(device)
    resolve = sub.resolve_subscription_context

    def disable_after_validation(token, session):
        context = resolve(token, session)
        with Session(session.get_bind()) as other:
            owner = _device(other).user
            owner.status = UserStatus.disabled
            other.commit()
        return context

    monkeypatch.setattr(sub, "resolve_subscription_context", disable_after_validation)
    _isolate_subscription_render(sub, monkeypatch)
    monkeypatch.setattr(sub, "_update_user_sub_bg", lambda *_: pytest.fail("stale background update"))

    def render(_db, ctx, _plan):
        assert ctx.is_disabled and not ctx.is_revoked and not ctx.user.proxies and not ctx.user.inbounds
        return sub.Response("disabled")

    monkeypatch.setattr(sub, "render_subscription", render)
    response = client.get(f"/sub/{token}{suffix.format(id=device_id)}", headers={"x-hwid": "phone"})
    if suffix.endswith("revoke"):
        assert response.status_code == 403
    else:
        assert (response.status_code, response.text) == (200, "disabled")
    db.expire_all()
    assert device.user.status == UserStatus.disabled
    assert device.user.subscription_token == (None if legacy else token)
    assert _device_response(device) == before


def test_link_generation_revocation_precedes_disabled(db):
    """При одновременном отзыве и выключении раскрывается только отзыв."""
    from app.db import crud
    from app.models.user import UserStatus

    owner = _device(db).user
    generation = crud._LinkGeneration.capture(owner)
    with Session(db.get_bind()) as other:
        changed = _device(other).user
        changed.status = UserStatus.disabled
        changed.sub_revoked_at = datetime.utcnow()
        changed.subscription_token = "new-generation"
        other.commit()
    with pytest.raises(crud.SubscriptionChanged):
        generation.lock_and_check(db, owner)


def test_web_reset_disabled_keeps_current_key_and_devices(client, db):
    """Только условный сброс кабинета запрещён для выключенной подписки."""
    from app.models.user import UserStatus

    device = _device(db)
    device.user.status = UserStatus.disabled
    device.user.subscription_token = "current"
    db.commit()
    response = client.post("/api/user/owner/revoke_sub_if_enabled")
    assert response.status_code == 409
    db.expire_all()
    assert device.user.subscription_token == "current"
    assert device.status == "active"


@pytest.mark.parametrize("disabled", [True, False])
def test_info_returns_live_status_and_omits_disabled_credentials(client, db, disabled):
    from app.db.models import Proxy
    from app.models.proxy import ProxyTypes
    from app.models.user import UserStatus
    from app.utils.jwt import create_subscription_token

    device = _device(db)
    token = create_subscription_token("owner")
    device.user.subscription_token = token
    device.user.status = UserStatus.disabled if disabled else UserStatus.active
    db.add(
        Proxy(
            user_id=device.user_id,
            type=ProxyTypes.VLESS,
            settings={"id": "35e4e39c-7d5c-4f4b-8b71-558e4f37ff53", "flow": ""},
        )
    )
    db.commit()
    response = client.get(f"/sub/{token}/info")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == ("disabled" if disabled else "active")
    if disabled:
        assert data["links"] == [] and data["proxies"] == {} and not data["subscription_url"]
        assert token not in response.text
    else:
        assert data["proxies"] and token in data["subscription_url"]


def test_web_reset_enabled_returns_no_content(client, db, routes, monkeypatch):
    from app.db.models import Proxy
    from app.models.proxy import ProxyTypes

    user_route, _ = routes
    monkeypatch.setattr(user_route.xray, "operations", MagicMock(), raising=False)
    device = _device(db)
    device.user.subscription_token = "current"
    db.add(
        Proxy(
            user_id=device.user_id,
            type=ProxyTypes.VLESS,
            settings={"id": "35e4e39c-7d5c-4f4b-8b71-558e4f37ff53", "flow": ""},
        )
    )
    db.commit()
    response = client.post("/api/user/owner/revoke_sub_if_enabled")
    assert (response.status_code, response.content) == (204, b"")
    db.expire_all()
    assert device.user.subscription_token != "current"
    assert device.status == "revoked"


def test_disable_and_restore_device_statuses_preserve_history(db, monkeypatch):
    """При выключении привязки скрыты, затем ранняя занимает место."""
    from app.db import crud
    from app.db.models import User, UserDevice
    from app.models.user import UserModify, UserStatusModify
    from app.subscription import bot_settings

    monkeypatch.setattr(bot_settings, "resolve_bot_settings", lambda _user: {"sub_device_limit_hard_mode": True})
    owner = db.query(User).filter_by(username="owner").one()
    phone = _device(db)
    phone.linked_at = SEEN + timedelta(minutes=5)
    earlier = UserDevice(user=owner, hwid="tablet", status="limited", first_seen=SEEN, linked_at=SEEN, last_seen=SEEN)
    unlinked = UserDevice(user=owner, hwid="old", status="unlinked", first_seen=SEEN, last_seen=SEEN)
    db.add_all([earlier, unlinked])
    db.commit()
    phone_seen = phone.last_seen
    crud.update_user(db, owner, UserModify(status=UserStatusModify.disabled))
    assert (phone.status, earlier.status, unlinked.status) == ("disabled", "disabled", "unlinked")
    assert phone.last_seen == phone_seen and earlier.last_seen == SEEN
    crud.update_user(db, owner, UserModify(status=UserStatusModify.active))
    assert (earlier.status, phone.status, unlinked.status) == ("active", "limited", "unlinked")
    assert phone.last_seen == phone_seen and earlier.last_seen == SEEN


def test_reset_traffic_preserves_disabled_status(db):
    """Сброс расхода не включает выключенного пользователя."""
    from app.db import crud
    from app.db.models import User
    from app.models.user import UserStatus

    owner = db.query(User).filter_by(username="owner").one()
    owner.status = UserStatus.disabled
    db.commit()
    crud.reset_user_data_usage(db, owner)
    assert owner.status == UserStatus.disabled


def test_mass_enable_restores_only_corresponding_batch_and_not_individually_disabled(db, monkeypatch):
    """Повтор и индивидуальная блокировка не включают чужие устройства."""
    from app.db import crud
    from app.db.models import User, UserDevice
    from app.models.user import UserModify, UserStatus, UserStatusModify
    from app.subscription import bot_settings

    monkeypatch.setattr(bot_settings, "resolve_bot_settings", lambda _user: {"sub_device_limit_hard_mode": True})
    first = db.query(User).filter_by(username="owner").one()
    second = db.query(User).filter_by(username="foreign").one()
    already = User(username="already", status=UserStatus.disabled)
    db.add_all([already, UserDevice(user=already, hwid="already", status="disabled")])
    db.commit()
    crud.disable_all_active_users(db)
    assert first.status == second.status == already.status == UserStatus.disabled
    crud.update_user(db, first, UserModify(status=UserStatusModify.disabled))
    crud.activate_all_disabled_users(db)
    assert first.status == already.status == UserStatus.disabled
    assert second.status == UserStatus.active
    assert _device(db).status == "disabled"
    crud.activate_all_disabled_users(db)
    assert first.status == already.status == UserStatus.disabled


def test_preserve_disabled_updates_future_expiry_without_enabling(db):
    """Продление с preserve_disabled не отменяет ручное выключение."""
    from app.db import crud
    from app.db.models import User
    from app.models.user import UserModify, UserStatus, UserStatusModify

    owner = db.query(User).filter_by(username="owner").one()
    owner.subscription_token = "original-key"
    db.commit()
    owner_id = owner.id
    crud.update_user(db, owner, UserModify(status=UserStatusModify.disabled))
    until = int((datetime.utcnow() + timedelta(days=30)).timestamp())
    for _ in range(2):
        crud.update_user(db, owner, UserModify(status=UserStatusModify.active, expire=until, preserve_disabled=True))
        db.expire_all()
        saved = db.query(User).filter_by(username="owner").one()
        assert saved.id == owner_id
        assert saved.subscription_token == "original-key"
        assert saved.sub_revoked_at is None
        assert saved.status == UserStatus.disabled
        assert saved.expire == until
        assert _device(db).status == "disabled"


def test_create_device_is_rejected_when_owner_disabled(db):
    """Прямое создание не обходит выключенную подписку."""
    from app.db import crud
    from app.db.models import User
    from app.models.user import UserDeviceCreate, UserStatus

    owner = db.query(User).filter_by(username="owner").one()
    owner.status = UserStatus.disabled
    db.commit()
    with pytest.raises(crud.SubscriptionDisabled):
        crud.create_user_device(db, owner, UserDeviceCreate(hwid="new"))
    assert crud.get_user_device_by_hwid(db, owner, "new") is None


def test_transition_is_rolled_back_with_outer_transaction(db):
    """При ошибке вызывающей транзакции статусы откатываются вместе."""
    from app.db import crud
    from app.db.models import User
    from app.models.user import UserModify, UserStatus, UserStatusModify

    owner = db.query(User).filter_by(username="owner").one()
    crud.update_user(db, owner, UserModify(status=UserStatusModify.disabled), commit=False)
    assert _device(db).status == "disabled"
    db.rollback()
    assert owner.status == UserStatus.active
    assert _device(db).status == "active"


@pytest.mark.parametrize("hard_mode, expected", [(True, ["active", "limited"]), (False, ["active", "active"])])
def test_restore_respects_current_device_limit_mode(db, monkeypatch, hard_mode, expected):
    """После отключения используются текущие лимит и режим."""
    from app.db import crud
    from app.db.models import User, UserDevice
    from app.models.user import UserModify, UserStatusModify
    from app.subscription import bot_settings

    monkeypatch.setattr(bot_settings, "resolve_bot_settings", lambda _user: {"sub_device_limit_hard_mode": hard_mode})
    owner = db.query(User).filter_by(username="owner").one()
    second = UserDevice(
        user=owner, hwid="second", status="limited", first_seen=SEEN + timedelta(minutes=2), last_seen=SEEN
    )
    db.add(second)
    db.commit()
    crud.update_user(db, owner, UserModify(status=UserStatusModify.disabled))
    crud.update_user(db, owner, UserModify(status=UserStatusModify.active))
    assert [_device(db).status, second.status] == expected


def test_preserve_disabled_keeps_mass_operation_membership(db):
    """Продление выключенного массово пользователя не меняет основание."""
    from app.db import crud
    from app.db.models import User
    from app.models.user import UserModify, UserStatusModify

    owner = db.query(User).filter_by(username="owner").one()
    crud.disable_all_active_users(db)
    operation = owner.mass_disable_operation
    crud.update_user(db, owner, UserModify(status=UserStatusModify.active, expire=2147483647, preserve_disabled=True))
    assert owner.mass_disable_operation == operation


def test_mass_enable_does_not_restore_older_operation_after_latest_is_cancelled(db):
    """Повтор массового включения не откатывает более раннюю операцию."""
    from app.db import crud
    from app.db.models import User
    from app.models.user import UserModify, UserStatus, UserStatusModify

    first = db.query(User).filter_by(username="owner").one()
    second = db.query(User).filter_by(username="foreign").one()
    second.status = UserStatus.disabled
    db.commit()
    crud.disable_all_active_users(db)
    crud.activate_all_disabled_users(db)
    crud.update_user(db, first, UserModify(status=UserStatusModify.disabled))
    crud.update_user(db, second, UserModify(status=UserStatusModify.active))
    crud.disable_all_active_users(db)
    crud.update_user(db, second, UserModify(status=UserStatusModify.disabled))
    crud.activate_all_disabled_users(db)
    crud.activate_all_disabled_users(db)
    assert first.status == second.status == UserStatus.disabled


def test_activating_expired_user_keeps_user_expired(db):
    """Включение устройства не должно продлевать истёкший срок."""
    from app.db import crud
    from app.db.models import User
    from app.models.user import UserModify, UserStatus, UserStatusModify

    owner = db.query(User).filter_by(username="owner").one()
    owner.expire = int((datetime.utcnow() - timedelta(days=1)).timestamp())
    db.commit()
    crud.update_user(db, owner, UserModify(status=UserStatusModify.disabled))
    crud.update_user(db, owner, UserModify(status=UserStatusModify.active))
    assert owner.status == UserStatus.expired


def test_repeated_mass_disable_does_not_replace_open_batch(db):
    """Новая подписка после массового отключения не изменяет незавершённый пакет."""
    from app.db import crud
    from app.db.models import User
    from app.models.user import UserStatus

    first = db.query(User).filter_by(username="owner").one()
    second = db.query(User).filter_by(username="foreign").one()
    second.status = UserStatus.disabled
    db.commit()
    crud.disable_all_active_users(db)
    operation = first.mass_disable_operation
    second.status = UserStatus.active
    db.commit()
    crud.disable_all_active_users(db)
    assert second.status == UserStatus.active
    assert first.mass_disable_operation == operation
    crud.activate_all_disabled_users(db)
    assert first.status == second.status == UserStatus.active


def test_mass_enable_does_not_restore_user_moved_to_other_admin(db):
    """Администратор не включает пользователя, который ему больше не принадлежит."""
    from app.db import crud
    from app.db.models import Admin, User
    from app.models.user import UserStatus

    first = db.query(User).filter_by(username="owner").one()
    admin_a = Admin(username="admin-a")
    admin_b = Admin(username="admin-b")
    first.admin = admin_a
    db.add_all([admin_a, admin_b])
    db.commit()
    crud.disable_all_active_users(db, admin_a)
    first.admin = admin_b
    db.commit()
    crud.activate_all_disabled_users(db, admin_a)
    assert first.status == UserStatus.disabled


def test_activating_next_plan_does_not_enable_disabled_user(db):
    """Смена отложенного тарифа не отменяет административную блокировку."""
    from app.db import crud
    from app.db.models import NextPlan, User
    from app.models.user import UserModify, UserStatus, UserStatusModify

    owner = db.query(User).filter_by(username="owner").one()
    crud.update_user(db, owner, UserModify(status=UserStatusModify.disabled))
    owner.next_plan = NextPlan(data_limit=100, expire=2147483647, add_remaining_traffic=True)
    db.commit()
    crud.reset_user_by_next(db, owner)
    assert owner.status == UserStatus.disabled
    assert _device(db).status == "disabled"


@pytest.mark.parametrize("mass", [False, True])
def test_traffic_reset_reloads_user_disabled_after_initial_read(db, mass):
    """Сброс расхода не включает пользователя, выключенного параллельно."""
    from app.db import crud
    from app.db.models import User
    from app.models.user import UserModify, UserStatus, UserStatusModify

    owner = db.query(User).filter_by(username="owner").one()
    owner.status = UserStatus.limited
    db.commit()
    owner_id = owner.id
    with Session(db.get_bind()) as other:
        changed = other.get(User, owner_id)
        crud.update_user(other, changed, UserModify(status=UserStatusModify.disabled))
    assert owner.status == UserStatus.limited
    if mass:
        crud.reset_all_users_data_usage(db)
    else:
        crud.reset_user_data_usage(db, owner)
    assert owner.status == UserStatus.disabled


def test_mass_enable_selects_incomplete_operation_when_timestamps_match(db):
    from app.db import crud
    from app.db.models import MassDisableOperation, User
    from app.models.user import UserStatus

    owner = db.query(User).filter_by(username="owner").one()
    stamp = datetime(2026, 1, 1)
    db.add_all(
        [
            MassDisableOperation(id="z", created_at=stamp, completed=True),
            MassDisableOperation(id="a", created_at=stamp, completed=False),
        ]
    )
    owner.status = UserStatus.disabled
    owner.mass_disable_operation = "a"
    owner.mass_disable_previous_status = "active"
    db.commit()
    crud.activate_all_disabled_users(db)
    assert owner.status == UserStatus.active
