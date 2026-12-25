import sys
import time
import types
from contextlib import nullcontext

import pytest

share = types.ModuleType("app.subscription.share")
share.generate_v2ray_links = lambda *args, **kwargs: []
sys.modules.setdefault("app.subscription.share", share)

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.base import Base
from app.db.models import Bot, User, UserDevice
from app.utils.device_metrics import collect_counts

if sys.modules.get("app.subscription.share") is share:
    del sys.modules["app.subscription.share"]


def test_counts_active_devices_and_users_over_limit():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        bot = Bot(username="bot")
        other = Bot(username="other")
        db.add_all([bot, other])
        db.flush()
        user = User(username="u", bot_id=bot.id, device_limit=2)
        empty = User(username="empty", bot_id=bot.id, device_limit=3)
        db.add(empty)
        unlimited = User(username="v", bot_id=other.id, device_limit=None)
        db.add_all([user, unlimited])
        db.flush()
        db.add_all(
            [
                UserDevice(user_id=user.id, hwid="a", status="active"),
                UserDevice(user_id=user.id, hwid="b", status="active"),
                UserDevice(user_id=user.id, hwid="c", status="revoked"),
                UserDevice(user_id=user.id, hwid="limited", status="limited"),
                UserDevice(user_id=unlimited.id, hwid="d", status="active"),
            ]
        )
        db.flush()
        assert collect_counts(db) == {str(bot.id): (2, 1, 1, 5), str(other.id): (1, 0, 0, 0)}


@pytest.mark.parametrize("limited_count", [0, 3])
def test_counts_keep_over_limit_users_when_devices_become_limited(limited_count):
    """Восемь привязок при лимите пять дают превышение в обоих режимах."""
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        bot = Bot(username="example")
        db.add(bot)
        db.flush()
        user = User(username="eight_devices", bot_id=bot.id, device_limit=5)
        at_limit = User(username="exactly_at_limit", bot_id=bot.id, device_limit=1)
        unassigned = User(username="no_bot", device_limit=0)
        empty = User(username="no_devices", bot_id=bot.id, device_limit=1)
        db.add_all([user, at_limit, unassigned, empty])
        db.flush()
        db.add_all(
            [
                UserDevice(user_id=user.id, hwid=str(i), status="limited" if i < limited_count else "active")
                for i in range(8)
            ]
            + [
                UserDevice(user_id=user.id, hwid="revoked", status="revoked"),
                UserDevice(user_id=user.id, hwid="unlinked", status="unlinked"),
                UserDevice(user_id=at_limit.id, hwid="at_limit", status="active"),
                UserDevice(user_id=at_limit.id, hwid="revoked", status="revoked"),
                UserDevice(user_id=at_limit.id, hwid="unlinked", status="unlinked"),
                UserDevice(user_id=unassigned.id, hwid="unlimited", status="active"),
            ]
        )
        db.flush()
        assert collect_counts(db) == {
            str(bot.id): (9 - limited_count, limited_count, 1, 7),
            "unassigned": (1, 0, 0, 0),
        }


def test_counts_exclude_hidden_statuses_and_emit_zero_for_user_without_devices():
    """Бот без живых привязок получает нули, а не теряет свой ряд."""
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        bot = Bot(username="empty")
        db.add(bot)
        db.flush()
        user = User(username="history_only", bot_id=bot.id, device_limit=1)
        db.add(user)
        db.flush()
        db.add_all(
            [
                UserDevice(user_id=user.id, hwid="revoked", status="revoked"),
                UserDevice(user_id=user.id, hwid="unlinked", status="unlinked"),
            ]
        )
        db.flush()
        assert collect_counts(db) == {str(bot.id): (0, 0, 0, 1)}


def test_only_current_subscriptions_contribute_to_all_device_metrics(monkeypatch):
    """По окончании последней подписки бот остаётся в снимке с четырьмя нулями."""
    now = 1_800_000_000
    monkeypatch.setattr(time, "time", lambda: now)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        bot = Bot(username="expired_only")
        db.add(bot)
        db.flush()
        for status, expire in [
            ("active", now - 1),
            ("active", now),
            ("expired", None),
            ("disabled", now + 60),
            ("on_hold", 0),
            ("limited", None),
            ("active", now + 1),
        ]:
            user = User(username=f"{status}_{expire}", bot_id=bot.id, status=status, expire=expire, device_limit=1)
            db.add(user)
            db.flush()
            db.add_all(
                [
                    UserDevice(user_id=user.id, hwid="a", status="active"),
                    UserDevice(user_id=user.id, hwid="b", status="limited"),
                ]
            )
        unlimited_time = User(username="no_expiry", status="active", expire=0, device_limit=1)
        db.add(unlimited_time)
        db.add_all(
            [
                UserDevice(user=unlimited_time, hwid="phone", status="active"),
                UserDevice(user=unlimited_time, hwid="tablet", status="limited"),
            ]
        )
        db.flush()
        assert collect_counts(db) == {str(bot.id): (1, 1, 1, 1), "unassigned": (1, 1, 1, 1)}
        now += 1
        assert collect_counts(db) == {str(bot.id): (0, 0, 0, 0), "unassigned": (1, 1, 1, 1)}


def test_collector_exposes_snapshot_and_last_success(monkeypatch):
    from app.utils import device_metrics

    monkeypatch.setattr(device_metrics, "_snapshot", {"1": (2, 3, 1, 5)})
    monkeypatch.setattr(device_metrics, "_last_success", 123.0)
    families = {metric.name: metric for metric in device_metrics.DeviceMetricsCollector().collect()}
    assert families["marzban_devices_active"].samples[0].value == 2
    assert families["marzban_devices_limit_total"].samples[0].value == 5
    assert families["marzban_devices_limit_total"].samples[0].labels == {"bot_id": "1"}
    assert families["marzban_devices_limited"].samples[0].value == 3
    assert families["marzban_users_device_limit_exceeded"].samples[0].value == 1
    assert families["marzban_device_metrics_last_success_timestamp_seconds"].samples[0].value == 123


def test_failed_refresh_keeps_previous_snapshot_and_success_time(monkeypatch):
    """Ошибка SQL не выдаёт старые значения за свежий успешный снимок."""
    from app import db
    from app.utils import device_metrics

    def fail(_db):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(db, "GetDB", lambda: nullcontext(object()))
    monkeypatch.setattr(device_metrics, "collect_counts", fail)
    monkeypatch.setattr(device_metrics, "_snapshot", {"1": (5, 3, 1, 7)})
    monkeypatch.setattr(device_metrics, "_last_success", 123.0)
    with pytest.raises(RuntimeError, match="database unavailable"):
        device_metrics.refresh()
    assert device_metrics._snapshot == {"1": (5, 3, 1, 7)}
    assert device_metrics._last_success == 123.0
