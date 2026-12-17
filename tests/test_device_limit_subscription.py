"""Регистрация устройств в /sub: лимит, ранжирование по first_seen, заглушки и last_ip."""

from __future__ import annotations

import sys
import types
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

for _name, _module in list(sys.modules.items()):
    if _name.startswith("app.") and not hasattr(_module, "__file__") and not hasattr(_module, "__path__"):
        del sys.modules[_name]

_share_stub = types.ModuleType("app.subscription.share")
_share_stub.generate_v2ray_links = lambda *args, **kwargs: []
sys.modules.setdefault("app.subscription.share", _share_stub)

from app.db import crud  # noqa: E402
from app.db.base import Base  # noqa: E402
from app.db.crud import (  # noqa: E402
    UNKNOWN_DEVICE_HWID,
    count_user_devices,
    get_user_device_by_hwid,
    is_device_within_limit,
    register_user_device,
)
from app.db.models import User, UserDevice  # noqa: E402
from app.models.user import UserDeviceResponse  # noqa: E402
from app.subscription.user_info import (  # noqa: E402
    get_subscription_user_info,
    resolve_device_limit_subscription_state,
)
from app.utils.client_ip import device_ip, get_client_ip  # noqa: E402

if sys.modules.get("app.subscription.share") is _share_stub:
    del sys.modules["app.subscription.share"]

USER_ID = 1001
BASE_SEEN = datetime(2026, 1, 1, 12, 0, 0)


class FakeSubUser:
    def __init__(self, proxies=None, inbounds=None):
        self.proxies = proxies if proxies is not None else {"vless": {"id": "x"}}
        self.inbounds = inbounds if inbounds is not None else {"vless": ["in"]}

    def model_copy(self, update=None):
        other = FakeSubUser(proxies=dict(self.proxies), inbounds=dict(self.inbounds))
        if update:
            other.proxies = update.get("proxies", other.proxies)
            other.inbounds = update.get("inbounds", other.inbounds)
        return other


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine, autoflush=False) as session:
        session.add(User(id=USER_ID, username="limit_user", created_at=datetime.utcnow(), device_limit=4))
        session.commit()
        yield session


def _user(db: Session) -> User:
    return db.query(User).filter(User.id == USER_ID).one()


def _add_device(db: Session, hwid: str, *, minutes: int, status: str = "active") -> UserDevice:
    seen = BASE_SEEN + timedelta(minutes=minutes)
    device = UserDevice(
        user_id=USER_ID,
        hwid=hwid,
        status=status,
        first_seen=seen,
        last_seen=seen,
    )
    db.add(device)
    db.commit()
    db.refresh(device)
    return device


def _resolve(
    db: Session, dbuser: User, hwid: str | None, *, hard_mode: bool, is_revoked: bool = False, is_expired: bool = False
):
    user = FakeSubUser()
    return resolve_device_limit_subscription_state(
        user,
        db,
        dbuser,
        is_revoked,
        is_expired,
        {"sub_device_limit_hard_mode": hard_mode},
        user_agent="Happ/1.0/Android",
        x_hwid=hwid,
        x_device_os="Android",
        x_ver_os="14",
        x_device_model="Pixel",
    )


def test_is_device_within_limit_first_n_by_first_seen(db):
    devices = [_add_device(db, f"hwid-{i}", minutes=i) for i in range(7)]
    dbuser = _user(db)
    for device in devices[:4]:
        assert is_device_within_limit(db, dbuser, device) is True
    for device in devices[4:]:
        assert is_device_within_limit(db, dbuser, device) is False
    assert is_device_within_limit(db, dbuser, None) is False


def test_is_device_within_limit_without_limit(db):
    dbuser = _user(db)
    dbuser.device_limit = None
    db.commit()
    device = _add_device(db, "hwid-a", minutes=0)
    assert is_device_within_limit(db, dbuser, device) is True
    assert is_device_within_limit(db, dbuser, None) is True


def test_existing_extras_soft_overlay_hard_only(db):
    devices = [_add_device(db, f"hwid-{i}", minutes=i) for i in range(7)]
    dbuser = _user(db)

    in_limit_user, limited, hard, unsupported = _resolve(db, dbuser, devices[0].hwid, hard_mode=False)
    assert (limited, hard, unsupported) == (False, False, False)
    assert in_limit_user.proxies

    extra_soft_user, limited, hard, unsupported = _resolve(db, dbuser, devices[4].hwid, hard_mode=False)
    assert (limited, hard, unsupported) == (True, False, False)
    assert extra_soft_user.proxies

    extra_hard_user, limited, hard, unsupported = _resolve(db, dbuser, devices[6].hwid, hard_mode=True)
    assert (limited, hard, unsupported) == (True, True, False)
    assert extra_hard_user.proxies == {}


def test_exactly_at_limit_known_device_is_clean(db):
    devices = [_add_device(db, f"hwid-{i}", minutes=i) for i in range(4)]
    dbuser = _user(db)
    user, limited, hard, unsupported = _resolve(db, dbuser, devices[3].hwid, hard_mode=True)
    assert (limited, hard, unsupported) == (False, False, False)
    assert user.proxies


def test_new_hwid_at_limit_soft_adds_overlay(db):
    for i in range(4):
        _add_device(db, f"hwid-{i}", minutes=i)
    dbuser = _user(db)
    user, limited, hard, unsupported = _resolve(db, dbuser, "hwid-new", hard_mode=False)
    assert (limited, hard, unsupported) == (True, False, False)
    assert user.proxies
    assert count_user_devices(db, dbuser) == 5
    assert get_user_device_by_hwid(db, dbuser, "hwid-new").status == "active"


def test_new_hwid_at_limit_hard_registers_and_blocks(db):
    for i in range(4):
        _add_device(db, f"hwid-{i}", minutes=i)
    dbuser = _user(db)
    user, limited, hard, unsupported = _resolve(db, dbuser, "hwid-new", hard_mode=True)
    assert (limited, hard, unsupported) == (True, True, False)
    assert user.proxies == {}
    assert count_user_devices(db, dbuser) == 5
    device = get_user_device_by_hwid(db, dbuser, "hwid-new")
    first_seen = device.first_seen
    assert device.status == "limited"
    user, limited, hard, unsupported = _resolve(db, dbuser, "hwid-new", hard_mode=True)
    assert (limited, hard, unsupported) == (True, True, False)
    assert user.proxies == {}
    assert count_user_devices(db, dbuser) == 5
    assert (device.status, device.first_seen) == ("limited", first_seen)
    first_device = get_user_device_by_hwid(db, dbuser, "hwid-0")
    first_device.status = "revoked"
    db.commit()
    user, limited, hard, unsupported = _resolve(db, dbuser, "hwid-new", hard_mode=True)
    assert (limited, hard, unsupported) == (False, False, False)
    assert user.proxies
    assert (device.status, device.first_seen) == ("active", first_seen)


def test_no_device_limit_adds_and_not_limited(db):
    dbuser = _user(db)
    dbuser.device_limit = None
    db.commit()
    user, limited, hard, unsupported = _resolve(db, dbuser, "hwid-new", hard_mode=True)
    assert (limited, hard, unsupported) == (False, False, False)
    assert user.proxies
    assert get_user_device_by_hwid(db, dbuser, "hwid-new") is not None


def test_register_soft_and_hard_allow_over_limit(db):
    dbuser = _user(db)
    for i in range(4):
        _add_device(db, f"hwid-{i}", minutes=i)

    registered, unsupported = register_user_device(db, dbuser, "soft-new", None, None, None, "Happ", hard_mode=False)
    assert (registered, unsupported) == (True, False)
    assert get_user_device_by_hwid(db, dbuser, "soft-new") is not None

    registered, unsupported = register_user_device(db, dbuser, "hard-new", None, None, None, "Happ", hard_mode=True)
    assert (registered, unsupported) == (True, False)
    assert get_user_device_by_hwid(db, dbuser, "hard-new") is not None


def test_unknown_hwid_constant_used_for_empty_header(db):
    dbuser = _user(db)
    registered, unsupported = register_user_device(db, dbuser, None, None, None, None, "Happ/1.0", hard_mode=False)
    assert (registered, unsupported) == (True, False)
    assert get_user_device_by_hwid(db, dbuser, UNKNOWN_DEVICE_HWID) is not None


def test_subscription_user_info_uses_regular_traffic():
    user = types.SimpleNamespace(used_traffic=50, data_limit=1000, expire=123)

    info = get_subscription_user_info(user)

    assert info == {"upload": 0, "download": 50, "total": 1000, "expire": 123}


def test_subscription_user_info_total_is_zero_without_data_limit():
    user = types.SimpleNamespace(used_traffic=50, data_limit=None, expire=0)

    info = get_subscription_user_info(user)

    assert info["download"] == 50
    assert info["total"] == 0


# --- NPVPN-2148: last_ip устройства ---

NODE_ADDRESSES = {"191.10.23.12"}


def _register(
    db: Session, hwid: str | None, client_ip: str | None, *, user_agent: str = "Happ/1.0", hard_mode: bool = False
):
    return register_user_device(
        db, _user(db), hwid, None, None, None, user_agent, hard_mode=hard_mode, client_ip=client_ip
    )


def test_new_device_stores_client_ip(db):
    _register(db, "hwid-ip", "8.8.8.8")
    assert get_user_device_by_hwid(db, _user(db), "hwid-ip").last_ip == "8.8.8.8"


def test_known_device_updates_client_ip(db):
    _register(db, "hwid-ip", "8.8.8.8")
    _register(db, "hwid-ip", "1.1.1.1")
    assert get_user_device_by_hwid(db, _user(db), "hwid-ip").last_ip == "1.1.1.1"


def test_none_client_ip_keeps_previous(db):
    _register(db, "hwid-ip", "8.8.8.8")
    _register(db, "hwid-ip", None)
    assert get_user_device_by_hwid(db, _user(db), "hwid-ip").last_ip == "8.8.8.8"


def test_unknown_device_stores_and_updates_client_ip(db):
    _register(db, None, "8.8.8.8")
    _register(db, None, "1.1.1.1")
    assert get_user_device_by_hwid(db, _user(db), UNKNOWN_DEVICE_HWID).last_ip == "1.1.1.1"


def test_rejected_unknown_device_keeps_ip(db):
    # unknown-устройство с другим user-agent отклоняется — IP не трогаем.
    _register(db, None, "8.8.8.8", user_agent="Happ/1.0")
    registered, unsupported = _register(db, None, "1.1.1.1", user_agent="v2rayNG/1.8")
    assert (registered, unsupported) == (False, True)
    assert get_user_device_by_hwid(db, _user(db), UNKNOWN_DEVICE_HWID).last_ip == "8.8.8.8"


def test_hard_mode_over_limit_device_stores_ip(db):
    for i in range(4):
        _add_device(db, f"hwid-{i}", minutes=i)
    registered, _ = _register(db, "hwid-blocked", "8.8.8.8", hard_mode=True)
    assert registered is True
    assert get_user_device_by_hwid(db, _user(db), "hwid-blocked").last_ip == "8.8.8.8"


def _resolve_with_ip(db: Session, hwid: str, client_ip: str | None, *, is_expired: bool = False):
    return resolve_device_limit_subscription_state(
        FakeSubUser(),
        db,
        _user(db),
        False,
        is_expired,
        {},
        user_agent="Happ/1.0/Android",
        x_hwid=hwid,
        x_device_os="Android",
        x_ver_os="14",
        x_device_model="Pixel",
        client_ip=client_ip,
    )


def _sub_request_ip(forwarded_for: str) -> str | None:
    """Та же композиция, что в build_render_context, без поднятия роутера."""
    request = types.SimpleNamespace(
        headers={"X-Forwarded-For": forwarded_for}, client=types.SimpleNamespace(host="172.18.0.5")
    )
    return device_ip(get_client_ip(request), NODE_ADDRESSES)


def test_sub_request_ip_reaches_device(db):
    _resolve_with_ip(db, "hwid-sub", _sub_request_ip("8.8.8.8"))
    assert get_user_device_by_hwid(db, _user(db), "hwid-sub").last_ip == "8.8.8.8"


def test_sub_request_through_node_keeps_previous_ip(db):
    _resolve_with_ip(db, "hwid-sub", _sub_request_ip("8.8.8.8"))
    _resolve_with_ip(db, "hwid-sub", _sub_request_ip("191.10.23.12"))
    assert get_user_device_by_hwid(db, _user(db), "hwid-sub").last_ip == "8.8.8.8"


def test_expired_subscription_does_not_register_ip(db):
    # у истёкшей подписки регистрации нет — и IP не пишется.
    _resolve_with_ip(db, "hwid-expired", "8.8.8.8", is_expired=True)
    assert get_user_device_by_hwid(db, _user(db), "hwid-expired") is None


def test_device_response_exposes_last_ip(db):
    # старое устройство без IP отдаётся с last_ip=None.
    old = _add_device(db, "hwid-old", minutes=0)
    _register(db, "hwid-new", "8.8.8.8")
    assert UserDeviceResponse.model_validate(old).last_ip is None
    new = get_user_device_by_hwid(db, _user(db), "hwid-new")
    assert UserDeviceResponse.model_validate(new).last_ip == "8.8.8.8"


def test_new_unknown_device_at_limit_hard_registers_and_blocks(db):
    for i in range(4):
        _add_device(db, f"hwid-{i}", minutes=i)
    user, limited, hard, unsupported = _resolve(db, _user(db), None, hard_mode=True)
    assert (limited, hard, unsupported) == (True, True, False)
    assert user.proxies == {}
    assert get_user_device_by_hwid(db, _user(db), UNKNOWN_DEVICE_HWID).status == "limited"


@pytest.mark.parametrize(
    ("limit", "hard_mode", "over_limit"), [(4, False, True), (5, True, False), (None, True, False)]
)
def test_limited_recovers_when_servers_are_available(db, limit, hard_mode, over_limit):
    """После роста/отключения лимита или перехода в мягкий режим возвращаются серверы."""
    for i in range(4):
        _add_device(db, f"hwid-{i}", minutes=i)
    device = _add_device(db, "recover", minutes=5, status="limited")
    dbuser = _user(db)
    dbuser.device_limit = limit
    db.commit()

    user, limited, hard, unsupported = _resolve(db, dbuser, "recover", hard_mode=hard_mode)

    assert (limited, hard, unsupported) == (over_limit, False, False)
    assert user.proxies
    assert device.status == "active"


def test_limited_device_keeps_its_rank_with_equal_first_seen(db):
    """Ограниченный HWID занимает место по first_seen/id после отзыва старого устройства."""
    dbuser = _user(db)
    dbuser.device_limit = 1
    db.commit()
    _add_device(db, "previous", minutes=0, status="revoked")
    older = _add_device(db, "older", minutes=1, status="limited")
    newer = _add_device(db, "newer", minutes=1)

    _, limited, hard, unsupported = _resolve(db, dbuser, "newer", hard_mode=True)
    assert (limited, hard, unsupported) == (True, True, False)
    assert (older.status, newer.status) == ("limited", "limited")

    user, limited, hard, unsupported = _resolve(db, dbuser, "older", hard_mode=True)
    assert (limited, hard, unsupported) == (False, False, False)
    assert user.proxies
    assert (older.status, newer.status) == ("active", "limited")


def test_revoked_subscription_refresh_reactivates_same_record(db):
    """Возвратившийся HWID участвует в очереди до commit при autoflush=False."""
    dbuser = _user(db)
    dbuser.device_limit = 1
    db.commit()
    returning = _add_device(db, "returning", minutes=0, status="revoked")
    original_identity = returning.id, returning.first_seen
    newer = _add_device(db, "newer", minutes=1)

    user, limited, hard, unsupported = _resolve(db, dbuser, "returning", hard_mode=True)

    assert (limited, hard, unsupported) == (False, False, False)
    assert user.proxies
    assert (returning.id, returning.first_seen) == original_identity
    assert (returning.status, newer.status) == ("active", "active")


def test_hard_refresh_commits_status_and_metadata_together(db):
    """Единственный commit обновляет метаданные и сразу сохраняет итоговый limited."""
    for i in range(4):
        _add_device(db, f"hwid-{i}", minutes=i)
    commits = []
    event.listen(db, "after_commit", lambda _session: commits.append(True))

    assert _register(db, "hard", "8.8.8.8", hard_mode=True) == (True, False)

    assert commits == [True]
    device = get_user_device_by_hwid(db, _user(db), "hard")
    assert (device.status, device.last_ip) == ("limited", "8.8.8.8")


@pytest.mark.parametrize(("is_revoked", "is_expired"), [(True, False), (False, True)])
def test_other_subscription_blocks_leave_registered_device_unchanged(db, is_revoked, is_expired):
    """Заглушки по сроку и отзыву подписки не меняют запись устройства."""
    for i in range(4):
        _add_device(db, f"hwid-{i}", minutes=i)
    device = _add_device(db, "existing-extra", minutes=5)
    last_seen = device.last_seen

    user, limited, hard, unsupported = _resolve(
        db, _user(db), device.hwid, hard_mode=True, is_revoked=is_revoked, is_expired=is_expired
    )

    assert not user.proxies
    assert (limited, hard, unsupported) == (False, False, False)
    assert (device.status, device.last_seen, device.user_agent) == ("active", last_seen, None)


def _simulate_stale_device_lookup(monkeypatch):
    lookup = crud._locked_device_by_hwid
    first_lookup = True

    def stale_lookup(db, dbuser, hwid):
        nonlocal first_lookup
        if first_lookup:
            first_lookup = False
            return None
        return lookup(db, dbuser, hwid)

    monkeypatch.setattr(crud, "_locked_device_by_hwid", stale_lookup)


@pytest.mark.parametrize("incoming_ua", ["Happ/1.0", "v2rayNG/1.8"])
def test_unknown_device_unique_conflict_rechecks_winner_ua(db, monkeypatch, incoming_ua):
    """Вставка встречает реальный UNIQUE-конфликт, затем UA сверяется с победителем."""
    for i in range(4):
        _add_device(db, f"hwid-{i}", minutes=i)
    winner = _add_device(db, UNKNOWN_DEVICE_HWID, minutes=5, status="revoked")
    winner.user_agent = "Happ/1.0"
    winner.last_ip = "8.8.8.8"
    db.commit()
    original_last_seen = winner.last_seen
    _simulate_stale_device_lookup(monkeypatch)

    outcome = _register(db, None, "1.1.1.1", user_agent=incoming_ua, hard_mode=True)

    if incoming_ua == "Happ/1.0":
        assert outcome == (True, False)
        assert (winner.status, winner.last_ip) == ("limited", "1.1.1.1")
    else:
        assert outcome == (False, True)
        assert (winner.status, winner.last_ip, winner.last_seen) == ("revoked", "8.8.8.8", original_last_seen)
    assert winner.user_agent == "Happ/1.0"


def test_registration_does_not_mask_unrelated_integrity_error(db, monkeypatch):
    """Победившая строка не превращает постороннюю ошибку целостности в регистрацию."""
    _add_device(db, UNKNOWN_DEVICE_HWID, minutes=0)
    db.execute(
        text(
            "CREATE TRIGGER cannot_register BEFORE INSERT ON user_devices "
            "BEGIN SELECT RAISE(ABORT, 'unrelated constraint'); END"
        )
    )
    db.commit()
    _simulate_stale_device_lookup(monkeypatch)

    with pytest.raises(IntegrityError, match="unrelated constraint"):
        _register(db, None, "8.8.8.8", hard_mode=True)


@pytest.mark.parametrize("code", [1213, 1205])
def test_registration_retries_only_deadlocks(db, monkeypatch, code):
    """Повтор после deadlock заново берёт блокировку, прочие ошибки передаются вызывающему."""
    from sqlalchemy.exc import OperationalError

    lock = crud._lock_device_owner
    calls = []

    def fail_once(session, user):
        calls.append(1)
        if len(calls) == 1:
            raise OperationalError("lock", {}, Exception(code, "failure"))
        lock(session, user)

    monkeypatch.setattr(crud, "_lock_device_owner", fail_once)
    if code == 1213:
        assert _register(db, "retry-device", "8.8.8.8", hard_mode=True) == (True, False)
        assert len(calls) == 2
    else:
        with pytest.raises(OperationalError):
            _register(db, "retry-device", "8.8.8.8", hard_mode=True)
        assert len(calls) == 1
