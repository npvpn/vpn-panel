import sys
import types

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
        user = User(username="u", bot_id=bot.id, device_limit=1)
        unlimited = User(username="v", bot_id=other.id, device_limit=None)
        db.add_all([user, unlimited])
        db.flush()
        db.add_all(
            [
                UserDevice(user_id=user.id, hwid="a", status="active"),
                UserDevice(user_id=user.id, hwid="b", status="active"),
                UserDevice(user_id=user.id, hwid="c", status="revoked"),
                UserDevice(user_id=unlimited.id, hwid="d", status="active"),
            ]
        )
        db.flush()
        assert collect_counts(db) == {str(bot.id): (2, 1), str(other.id): (1, 0)}


def test_collector_exposes_snapshot_and_last_success(monkeypatch):
    from app.utils import device_metrics

    monkeypatch.setattr(device_metrics, "_snapshot", {"1": (2, 1)})
    monkeypatch.setattr(device_metrics, "_last_success", 123.0)
    families = {metric.name: metric for metric in device_metrics.DeviceMetricsCollector().collect()}
    assert families["marzban_devices_active"].samples[0].value == 2
    assert families["marzban_users_device_limit_exceeded"].samples[0].value == 1
    assert families["marzban_device_metrics_last_success_timestamp_seconds"].samples[0].value == 123
