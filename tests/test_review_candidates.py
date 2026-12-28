from datetime import datetime, timedelta

from sqlalchemy import event

from tests.test_host_balancing_db import db  # noqa: F401

# isort: split
from app.db.models import BotAccessRevocation, NotificationReminder, User
from app.db.review import active_candidates, hold_candidates
from app.models.user import ReminderType

NOW = datetime(2026, 12, 28, 12)
TS = int(NOW.timestamp())


def add(db, uid, **fields):
    db.add(User(id=uid, username=f"user{uid}", **fields))
    db.flush()


def ids(users):
    return [u.id for u in users]


def test_active_boundaries_and_no_unrelated_loads(db):
    add(db, 1, data_limit=100, used_traffic=100)
    add(db, 2, expire=TS)
    add(db, 3, expire=TS - 1, status="disabled")
    add(db, 4, expire=0, data_limit=0, used_traffic=1000)
    add(db, 5, expire=TS + 1, data_limit=100, used_traffic=99)
    loaded = []
    event.listen(db, "loaded_as_persistent", lambda _, obj: loaded.append(obj.id) if isinstance(obj, User) else None)
    assert ids(active_candidates(db, NOW, [], [])) == [1, 2]
    assert loaded == [1, 2]


def test_only_current_threshold_with_no_live_reminder(db):
    for uid in range(1, 5):
        add(db, uid, data_limit=100, used_traffic=90)
    for uid, threshold, expiry in [(1, 90, None), (2, 80, None), (3, 90, NOW - timedelta(seconds=1))]:
        db.add(NotificationReminder(user_id=uid, type=ReminderType.data_usage, threshold=threshold, expires_at=expiry))
    add(db, 5, expire=TS + 4 * 86400)
    add(db, 6, expire=TS + 4 * 86400 - 1)
    add(db, 7, expire=TS + 86400)
    db.add(NotificationReminder(user_id=7, type=ReminderType.expiration_date, threshold=1, expires_at=NOW))
    add(db, 8, expire=TS, data_limit=100, used_traffic=90)
    db.add(NotificationReminder(user_id=8, type=ReminderType.data_usage, threshold=90))
    db.flush()
    assert ids(active_candidates(db, NOW, [80, 90], [3, 1])) == [2, 3, 4, 6, 8]


def test_hold_uses_last_edit_and_includes_exact_timeout(db):
    yesterday = NOW - timedelta(days=1)
    for uid, fields in enumerate(
        [
            dict(online_at=yesterday),
            dict(edit_at=NOW, online_at=yesterday),
            dict(on_hold_timeout=NOW),
            dict(on_hold_timeout=NOW + timedelta(seconds=1)),
            {},
        ],
        1,
    ):
        add(db, uid, status="on_hold", created_at=yesterday, **fields)
    assert ids(hold_candidates(db, NOW)) == [1, 3]


def test_next_page_rechecks_status_and_keeps_id_order(db):
    db.execute(User.__table__.insert(), [dict(id=i, username=f"user{i}", expire=TS) for i in range(1, 503)])
    db.commit()
    pending = active_candidates(db, NOW, [], [])
    assert [next(pending).id for _ in range(500)] == list(range(1, 501))
    db.query(User).filter(User.id == 501).update({"status": "disabled"})
    db.commit()
    assert ids(pending) == [502]


def test_review_changes_only_due_users_and_applies_next_plan(db, monkeypatch):
    from contextlib import nullcontext
    from importlib.util import module_from_spec, spec_from_file_location
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import Mock

    import app.utils
    from app.db.models import NextPlan
    from app.services import bot_access_delivery as delivery

    monkeypatch.setattr(app.utils, "report", Mock(), raising=False)
    spec = spec_from_file_location(
        "review_job_test", Path(__file__).resolve().parents[1] / "app" / "jobs/review_users.py"
    )
    job = module_from_spec(spec)
    spec.loader.exec_module(job)

    add(db, 1, data_limit=100, used_traffic=100, expire=1)
    add(db, 2, expire=1)
    add(db, 3, expire=1, data_limit=100, used_traffic=100, next_plan=NextPlan(data_limit=200, fire_on_either=True))
    add(db, 4, status="on_hold", on_hold_timeout=datetime(2020, 1, 1))
    add(db, 5, expire=0)
    add(db, 6, expire=1)
    db.commit()

    def candidates_with_renewal(session, *args):
        for candidate in active_candidates(session, *args):
            if candidate.id == 6:
                # The snapshot is stale after another renewal writes the row.
                session.query(User).filter(User.id == 6).update({"expire": 0}, synchronize_session=False)
            yield candidate

    def expect_committed_report(*, status, **_kwargs):
        if status in ("limited", "expired"):
            assert db.in_transaction() is False

    reset_report = Mock()
    schedule_remote = Mock()
    local = []
    monkeypatch.setattr("app.services.bot_access_delivery.schedule_ready_nodes", schedule_remote)
    monkeypatch.setattr(job, "GetDB", lambda: nullcontext(db))
    monkeypatch.setattr(job, "active_candidates", candidates_with_renewal)
    monkeypatch.setattr(job, "WEBHOOK_ADDRESS", [])
    monkeypatch.setattr(job, "start_user_expire", Mock())
    monkeypatch.setattr(job, "UserResponse", Mock())
    monkeypatch.setattr(
        job, "report", SimpleNamespace(status_change=expect_committed_report, user_data_reset_by_next=reset_report)
    )
    monkeypatch.setattr(delivery, "queue_master_access", local.extend)
    monkeypatch.setattr(
        job, "xray", SimpleNamespace(operations=SimpleNamespace(remove_user=Mock(), update_user=Mock()))
    )
    job.review()
    assert [s.value for (s,) in db.query(User.status).order_by(User.id)] == [
        "limited",
        "expired",
        "active",
        "active",
        "active",
        "active",
    ]
    assert [
        (row.node_id, row.user_id, row.email)
        for row in db.query(BotAccessRevocation).order_by(BotAccessRevocation.node_id, BotAccessRevocation.user_id)
    ] == [(node, uid, f"{uid}.user{uid}") for node in (1, 2, 9) for uid in (1, 2)]
    assert {(item.user_id, item.email) for item in local} == {(1, "1.user1"), (2, "2.user2")}
    assert schedule_remote.called
    job.xray.operations.remove_user.assert_not_called()
    renewed = db.get(User, 3)
    assert (renewed.data_limit, renewed.used_traffic, renewed.next_plan) == (200, 0, None)
    job.xray.operations.update_user.assert_called_once_with(renewed)
    reset_report.assert_called_once()
