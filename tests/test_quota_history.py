"""История почасового трафика сохраняется при сбросах квоты."""

from __future__ import annotations

import sys
import types
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

_share_stub = types.ModuleType("app.subscription.share")
_share_stub.generate_v2ray_links = lambda *_args, **_kwargs: []
sys.modules.setdefault("app.subscription.share", _share_stub)

from app.db import crud  # noqa: E402
from app.db.base import Base  # noqa: E402
from app.db.models import Admin, NextPlan, Node, NodeUserUsage, User  # noqa: E402
from app.jobs import record_usages  # noqa: E402
from app.jobs import reset_user_data_usage as reset_job  # noqa: E402
from app.subscription.page import next_quota_reset_at  # noqa: E402

if sys.modules.get("app.subscription.share") is _share_stub:
    del sys.modules["app.subscription.share"]


@pytest.mark.parametrize("method", ["manual", "scheduled", "next", "bulk"])
def test_reset_preserves_hourly_usage_in_reports(method, monkeypatch):
    """До и после сброса одна почасовая запись содержит сумму 80 + 30."""
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        admin = Admin(username="admin", hashed_password="x")
        user = User(
            username="user",
            admin=admin,
            used_traffic=80,
            data_limit=100,
            created_at=datetime(2020, 1, 1),
            data_limit_reset_strategy="month",
        )
        node = Node(id=1, name="node", address="127.0.0.1", port=1, api_port=2)
        db.add_all([user, node])
        if method == "next":
            user.next_plan = NextPlan(data_limit=100, add_remaining_traffic=True)
        db.commit()

        class DBContext:
            def __enter__(self):
                return db

            def __exit__(self, *args):
                pass

        monkeypatch.setattr(record_usages, "GetDB", DBContext)
        record_usages.record_user_stats([{"uid": user.id, "value": 80}], node.id)
        db.commit()
        if method == "manual":
            crud.reset_user_data_usage(db, user)
        elif method == "scheduled":
            monkeypatch.setattr(reset_job, "GetDB", DBContext)
            monkeypatch.setattr(reset_job, "get_users", lambda *_args, **_kwargs: [user])
            reset_job.reset_user_data_usage()
        elif method == "next":
            crud.reset_user_by_next(db, user)
        else:
            crud.reset_all_users_data_usage(db, admin)
            assert (datetime.utcnow() - user.last_traffic_reset_time).total_seconds() < 5
        record_usages.record_user_stats([{"uid": user.id, "value": 30}], node.id)
        db.commit()
        assert db.query(NodeUserUsage).one().used_traffic == 110
        start, end = datetime(2020, 1, 1), datetime(2100, 1, 1)
        assert next(x.used_traffic for x in crud.get_user_usages(db, user, start, end) if x.node_id == node.id) == 110
        assert (
            next(
                x.used_traffic
                for x in crud.get_all_users_usages(db, [admin.username], start, end)
                if x.node_id == node.id
            )
            == 110
        )
        if method == "manual":
            db.add(
                NodeUserUsage(
                    user_id=user.id, node_id=node.id, created_at=datetime.utcnow() - timedelta(days=31), used_traffic=9
                )
            )
            db.commit()
            monkeypatch.setattr(record_usages, "NODE_USER_USAGE_RETENTION_DAYS", 30)
            record_usages.cleanup_node_user_usages()
            assert db.query(NodeUserUsage).one().used_traffic == 110


def test_monthly_reset_date_is_only_shown_before_expiry():
    """Дата учитывает предыдущий сброс или создание и срок подписки."""
    from datetime import datetime, timedelta
    from types import SimpleNamespace

    start = datetime(2026, 1, 1)
    user = SimpleNamespace(data_limit_reset_strategy="month", last_traffic_reset_time=start, expire=None)
    expected = start + timedelta(days=30)
    assert next_quota_reset_at(user) == expected
    user.expire = int((expected - timedelta(seconds=1)).replace(tzinfo=UTC).timestamp())
    assert next_quota_reset_at(user) is None
    user.data_limit_reset_strategy = "no_reset"
    assert next_quota_reset_at(user) is None
