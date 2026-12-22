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


@pytest.mark.parametrize("hard_mode", [False, True])
@pytest.mark.parametrize("limit", [1, None])
def test_unlinked_unknown_device_accepts_new_client_when_slot_free(db, hard_mode, limit):
    """После отвязки другое приложение без HWID может занять место, старое его не перехватит."""
    owner = _user(db)
    owner.device_limit = limit
    db.commit()
    _register(db, None, "8.8.8.8", user_agent="OldApp/1")
    device = get_user_device_by_hwid(db, owner, UNKNOWN_DEVICE_HWID)
    identity = device.id, device.first_seen
    crud.unlink_user_device(db, device)

    user, over, blocked, unsupported = _resolve(db, owner, None, hard_mode=hard_mode)
    assert not unsupported and not over and not blocked and user.proxies
    assert (device.id, device.first_seen) == identity
    assert (device.status, device.user_agent) == ("active", "Happ/1.0/Android")
    assert count_user_devices(db, owner) == 1
    assert (device.device_model, device.last_ip) == ("Pixel", None)

    assert _register(db, None, "1.1.1.1", user_agent="OldApp/1", hard_mode=hard_mode) == (False, True)
    assert device.user_agent == "Happ/1.0/Android"


@pytest.mark.parametrize("hard_mode", [False, True])
def test_unlinked_unknown_device_cannot_be_replaced_until_a_slot_is_free(db, hard_mode):
    """При полном лимите новый клиент получает заглушку, но не присваивает запись старого."""
    owner = _user(db)
    owner.device_limit = 1
    db.commit()
    _register(db, None, "8.8.8.8", user_agent="OldApp/1")
    device = get_user_device_by_hwid(db, owner, UNKNOWN_DEVICE_HWID)
    crud.unlink_user_device(db, device)
    keeper = _add_device(db, "phone", minutes=0)
    before = device.user_agent, device.last_ip, device.last_seen, device.linked_at

    user, over, blocked, unsupported = _resolve(db, owner, None, hard_mode=hard_mode)
    assert (over, blocked, unsupported) == (True, True, False)
    assert not user.proxies and device.status == "unlinked" and keeper.status == "active"
    assert (device.user_agent, device.last_ip, device.last_seen, device.linked_at) == before

    crud.unlink_user_device(db, keeper)
    user, over, blocked, unsupported = _resolve(db, owner, None, hard_mode=hard_mode)
    assert not unsupported and not over and not blocked and user.proxies
    assert (device.status, device.user_agent) == ("active", "Happ/1.0/Android")


def test_unlinked_unknown_device_does_not_replace_known_agent_with_empty_value(db):
    """Пустой заголовок не должен восстановить запись с чужим User-Agent."""
    _register(db, None, "8.8.8.8", user_agent="OldApp/1")
    device = get_user_device_by_hwid(db, _user(db), UNKNOWN_DEVICE_HWID)
    crud.unlink_user_device(db, device)

    assert _register(db, None, "1.1.1.1", user_agent=" ") == (False, True)
    assert (device.status, device.user_agent) == ("unlinked", "OldApp/1")


@pytest.mark.parametrize("status", ["active", "limited"])
def test_other_unknown_status_still_rejects_different_user_agent(db, status):
    """Другое приложение без HWID не может перехватить действующую привязку."""
    owner = _user(db)
    device = _add_device(db, UNKNOWN_DEVICE_HWID, minutes=0, status=status)
    device.user_agent = "OldApp/1"
    db.commit()

    user, over, blocked, unsupported = _resolve(db, owner, None, hard_mode=True)
    assert (over, blocked, unsupported) == (False, False, True)
    assert not user.proxies
    assert (device.status, device.user_agent) == (status, "OldApp/1")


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


@pytest.mark.parametrize("hard_mode", [False, True])
def test_unlinked_does_not_displace_replacement_or_return_on_repeated_refresh(db, hard_mode):
    owner = _user(db)
    owner.device_limit = 3
    db.commit()
    removed = _add_device(db, "oldest", minutes=0, status="unlinked")
    identity = removed.id, removed.first_seen
    for i in range(2):
        _add_device(db, f"existing-{i}", minutes=i + 1)
    _resolve(db, owner, "replacement", hard_mode=hard_mode)

    for _ in range(2):
        user, over, blocked, unsupported = _resolve(db, owner, "oldest", hard_mode=hard_mode)
        assert (over, blocked, unsupported) == (True, True, False)
        assert not user.proxies
        assert removed.status == "unlinked"
        assert count_user_devices(db, owner) == 3
    assert (removed.id, removed.first_seen) == identity
    user, over, blocked, _ = _resolve(db, owner, "replacement", hard_mode=hard_mode)
    assert user.proxies and not over and not blocked


@pytest.mark.parametrize("first", ["limited", "unlinked", "new"])
def test_first_request_claims_vacancy_without_reservation(db, first):
    owner = _user(db)
    owner.device_limit = 1
    db.commit()
    for i, status in enumerate(("limited", "unlinked")):
        _add_device(db, status, minutes=i, status=status)
    assert count_user_devices(db, owner) == 1
    assert not crud.is_device_limit_reached(db, owner)
    user, over, blocked, _ = _resolve(db, owner, first, hard_mode=True)
    assert user.proxies and not over and not blocked
    for name in ("limited", "unlinked", "new"):
        if name != first:
            user, over, blocked, _ = _resolve(db, owner, name, hard_mode=True)
            assert not user.proxies and over and blocked
            assert get_user_device_by_hwid(db, owner, name).status == ("unlinked" if name == "unlinked" else "limited")
    assert get_user_device_by_hwid(db, owner, first).status == "active"


@pytest.mark.parametrize("limit", [None, 0, 2])
def test_rebinding_preserves_history_but_has_last_priority_on_downgrade(db, limit):
    owner = _user(db)
    owner.device_limit = limit
    db.commit()
    returning = _add_device(db, "returning", minutes=0, status="unlinked")
    identity = returning.id, returning.first_seen
    keeper = _add_device(db, "keeper", minutes=1)
    user, over, blocked, _ = _resolve(db, owner, "returning", hard_mode=True)
    assert user.proxies and not over and not blocked
    assert (returning.id, returning.first_seen, returning.status) == (*identity, "active")
    _resolve(db, owner, "keeper", hard_mode=True)
    owner.device_limit = 1
    db.commit()
    assert is_device_within_limit(db, owner, keeper)
    assert not is_device_within_limit(db, owner, returning)
    assert _resolve(db, owner, "returning", hard_mode=True)[2]
    assert (returning.status, keeper.status) == ("limited", "active")


@pytest.mark.parametrize("hard", [False, True])
def test_revoked_on_valid_link_cannot_evict_active_device(db, hard):
    owner = _user(db)
    owner.device_limit = 1
    db.commit()
    returning = _add_device(db, "returning", minutes=0, status="revoked")
    original_identity = returning.id, returning.first_seen
    newer = _add_device(db, "newer", minutes=1)
    user, over, blocked, unsupported = _resolve(db, owner, "returning", hard_mode=hard)
    assert (over, blocked, unsupported) == (True, hard, False)
    assert bool(user.proxies) != hard
    assert (returning.id, returning.first_seen) == original_identity
    assert returning.status == ("limited" if hard else "active")
    assert not _resolve(db, owner, "newer", hard_mode=True)[2]
    assert newer.status == "active"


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
    winner = _add_device(db, UNKNOWN_DEVICE_HWID, minutes=5, status="limited")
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
        assert (winner.status, winner.last_ip, winner.last_seen) == ("limited", "8.8.8.8", original_last_seen)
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


def test_registration_cannot_restore_an_old_link_after_concurrent_reset(db):
    user = _user(db)
    _add_device(db, "phone", minutes=0, status="revoked")
    user.subscription_token = "old-generation"
    db.commit()
    assert user.subscription_token == "old-generation"
    with Session(db.get_bind()) as other:
        current = _user(other)
        current.sub_revoked_at = datetime.utcnow()
        current.subscription_token = "new-generation"
        other.commit()

    with pytest.raises(crud.SubscriptionChanged):
        _resolve(db, user, "phone", hard_mode=True)
    with Session(db.get_bind()) as fresh:
        assert get_user_device_by_hwid(fresh, _user(fresh), "phone").status == "revoked"
