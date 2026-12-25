"""Aggregated device-limit metrics for Prometheus."""

import time
from datetime import UTC, datetime
from threading import Lock

from prometheus_client import REGISTRY
from prometheus_client.core import GaugeMetricFamily
from sqlalchemy import and_, case, func, select

from app.db.models import User, UserDevice


def collect_counts(db):
    current_subscription = User.active_subscription_at(int(time.time()))
    # Условие в JOIN сохраняет нулевой ряд бота после истечения последней подписки.
    per_user = (
        select(
            User.bot_id.label("bot_id"),
            case((current_subscription, User.device_limit), else_=0).label("device_limit"),
            func.count(UserDevice.id).label("devices"),
            func.sum(case((UserDevice.status == "active", 1), else_=0)).label("active"),
            func.sum(case((UserDevice.status == "limited", 1), else_=0)).label("limited"),
        )
        .outerjoin(
            UserDevice,
            and_(UserDevice.user_id == User.id, current_subscription, UserDevice.status.in_(("active", "limited"))),
        )
        .group_by(User.id, User.bot_id, User.device_limit, User.status, User.expire)
        .subquery()
    )
    rows = db.execute(
        select(
            per_user.c.bot_id,
            func.sum(per_user.c.active),
            func.sum(per_user.c.limited),
            func.sum(
                case(
                    (per_user.c.device_limit > 0, case((per_user.c.devices > per_user.c.device_limit, 1), else_=0)),
                    else_=0,
                )
            ),
            func.sum(case((per_user.c.device_limit > 0, per_user.c.device_limit), else_=0)),
        ).group_by(per_user.c.bot_id)
    ).all()
    return {
        str(bot_id) if bot_id is not None else "unassigned": (
            int(active),
            int(limited),
            int(exceeded),
            int(limit_total),
        )
        for bot_id, active, limited, exceeded, limit_total in rows
    }


_lock = Lock()
_snapshot: dict[str, tuple[int, int, int, int]] = {}
_last_success = 0.0


def refresh():
    from app.db import GetDB

    with GetDB() as db:
        counts = collect_counts(db)
    global _snapshot, _last_success
    with _lock:
        _snapshot = counts
        _last_success = datetime.now(UTC).timestamp()


class DeviceMetricsCollector:
    def collect(self):
        with _lock:
            counts = _snapshot.copy()
            last_success = _last_success
        active = GaugeMetricFamily(
            "marzban_devices_active", "Active devices on current subscriptions", labels=["bot_id"]
        )
        limited = GaugeMetricFamily(
            "marzban_devices_limited",
            "Devices with a full device-limit stub on current subscriptions",
            labels=["bot_id"],
        )
        exceeded = GaugeMetricFamily(
            "marzban_users_device_limit_exceeded", "Current subscriptions above their device limit", labels=["bot_id"]
        )
        limit_total = GaugeMetricFamily(
            "marzban_devices_limit_total", "Sum of positive device limits on current subscriptions", labels=["bot_id"]
        )
        for bot_id, (devices, limited_devices, users, limit) in counts.items():
            active.add_metric([bot_id], devices)
            limited.add_metric([bot_id], limited_devices)
            exceeded.add_metric([bot_id], users)
            limit_total.add_metric([bot_id], limit)
        yield active
        yield limited
        yield exceeded
        yield limit_total
        yield GaugeMetricFamily(
            "marzban_device_metrics_last_success_timestamp_seconds",
            "Last successful device metrics refresh",
            value=last_success,
        )


REGISTRY.register(DeviceMetricsCollector())
