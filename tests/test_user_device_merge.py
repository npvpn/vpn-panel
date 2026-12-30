"""Перенос привязок устройств при объединении аккаунтов."""

import sys
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session


@pytest.fixture
def db(tmp_path, monkeypatch):
    share = MagicMock()
    share.__name__ = "app.subscription.share"
    monkeypatch.setitem(sys.modules, "app.subscription.share", share)
    monkeypatch.setitem(sys.modules, "app.utils.report", MagicMock())
    from app.db.base import Base
    from app.db.models import Bot, User, UserDevice
    from app.services import bot_access_delivery
    from app.subscription import bot_settings

    monkeypatch.setattr(bot_settings, "resolve_bot_settings", lambda _user: {"sub_device_limit_hard_mode": True})
    monkeypatch.setattr(bot_access_delivery, "queue_master_access", MagicMock())
    monkeypatch.setattr(bot_access_delivery, "schedule_ready_nodes", MagicMock())
    engine = create_engine(f"sqlite:///{tmp_path / 'merge.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    with Session(engine, autoflush=False) as session:
        bot = Bot(username="mybot")
        source = User(username="source", bot=bot, device_limit=2)
        target = User(username="target", bot=bot, device_limit=1)
        now = datetime(2026, 1, 1)
        session.add_all(
            [
                UserDevice(user=source, hwid="phone", status="active", first_seen=now, linked_at=now, last_seen=now),
                UserDevice(
                    user=source, hwid="tablet", status="limited", first_seen=now + timedelta(minutes=1), last_seen=now
                ),
                UserDevice(user=source, hwid="retired", status="unlinked", first_seen=now, last_seen=now),
                UserDevice(
                    user=target, hwid="laptop", status="active", first_seen=now + timedelta(minutes=2), last_seen=now
                ),
                UserDevice(user=target, hwid="tablet", status="revoked", first_seen=now, last_seen=now),
            ]
        )
        session.commit()
        yield session
    engine.dispose()


def test_merge_keeps_history_does_not_restore_revoked_and_is_idempotent(db):
    """Копируются только привязки, совпадение с revoked остаётся revoked."""
    from app.db.models import User, UserDevice
    from app.models.user import UserStatus
    from app.services.user_device_merge import merge_devices

    first = merge_devices(db, bot_username="mybot", source_username="source", target_username="target")
    assert first.username == "source" and first.status == UserStatus.disabled
    source = db.query(User).filter_by(username="source").one()
    target = db.query(User).filter_by(username="target").one()
    src = {d.hwid: d.status for d in db.query(UserDevice).filter_by(user_id=source.id)}
    dst = {d.hwid: d.status for d in db.query(UserDevice).filter_by(user_id=target.id)}
    assert src == {"phone": "disabled", "tablet": "disabled", "retired": "unlinked"}
    assert dst == {"phone": "active", "tablet": "revoked", "laptop": "limited"}
    merge_devices(db, bot_username="mybot", source_username="source", target_username="target")
    assert db.query(UserDevice).filter_by(user_id=target.id).count() == 3


def test_merge_rejects_cross_bot_without_changes(db):
    """Чужой бот не может переносить устройства."""
    from app.db.models import User
    from app.models.user import UserStatus
    from app.services.user_device_merge import DeviceMergeForbidden, merge_devices

    with pytest.raises(DeviceMergeForbidden):
        merge_devices(db, bot_username="other", source_username="source", target_username="target")
    assert db.query(User).filter_by(username="source").one().status == UserStatus.active


def test_merge_keeps_target_disabled_and_device_history(db):
    """Выключенная целевая подписка не получает работающих привязок."""
    from app.db.models import User, UserDevice
    from app.models.user import UserStatus
    from app.services.user_device_merge import merge_devices

    target = db.query(User).filter_by(username="target").one()
    target.status = UserStatus.disabled
    db.commit()
    merge_devices(db, bot_username="mybot", source_username="source", target_username="target")
    assert target.status == UserStatus.disabled
    devices = {d.hwid: d for d in db.query(UserDevice).filter_by(user_id=target.id)}
    assert devices["phone"].status == devices["laptop"].status == "disabled"
    assert devices["tablet"].status == "revoked"
    assert devices["phone"].last_seen == datetime(2026, 1, 1)


def test_merge_same_user_is_noop_and_missing_source_is_not_found(db):
    """Одинаковый пользователь сохраняет доступ, отсутствующий — 404."""
    from app.db.models import User
    from app.models.user import UserStatus
    from app.services.user_device_merge import DeviceMergeNotFound, merge_devices

    merge_devices(db, bot_username="mybot", source_username="source", target_username="SOURCE")
    assert db.query(User).filter_by(username="source").one().status == UserStatus.active
    with pytest.raises(DeviceMergeNotFound):
        merge_devices(db, bot_username="mybot", source_username="missing", target_username="target")


def test_merge_route_checks_sudo_and_retries_access_delivery(db, monkeypatch):
    """Только суперпользователь может вызвать маршрут; ответ подтверждает перенос."""
    import importlib.util
    from pathlib import Path
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy import event

    from app.db import get_db
    from app.db.models import UserDevice
    from app.models.admin import Admin
    from app.services import bot_access_delivery as delivery

    path = Path(__file__).resolve().parents[1] / "app/routers/user_device_merge.py"
    spec = importlib.util.spec_from_file_location("user_device_merge_test_router", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    app = FastAPI()
    app.include_router(module.router)
    app.dependency_overrides[get_db] = lambda: db
    payload = {"bot_username": "mybot", "source_username": "source", "target_username": "target"}
    with TestClient(app) as client:
        assert client.post("/api/users/merge-devices", json=payload).status_code == 401
        monkeypatch.setattr(Admin, "get_admin", lambda _token, _db: SimpleNamespace(is_sudo=False))
        assert (
            client.post("/api/users/merge-devices", json=payload, headers={"Authorization": "Bearer token"}).status_code
            == 403
        )
        app.dependency_overrides[Admin.check_sudo_admin] = lambda: SimpleNamespace(is_sudo=True)
        response = client.post("/api/users/merge-devices", json=payload)
        before = [(d.id, d.status, d.last_seen) for d in db.query(UserDevice).order_by(UserDevice.id)]
        statements = []

        def log_statement(_conn, _cursor, statement, _parameters, _context, _executemany):
            statements.append(statement.lower())

        event.listen(db.bind, "before_cursor_execute", log_statement)
        repeated = client.post("/api/users/merge-devices", json=payload)
        event.remove(db.bind, "before_cursor_execute", log_statement)
        after = [(d.id, d.status, d.last_seen) for d in db.query(UserDevice).order_by(UserDevice.id)]
    assert response.status_code == repeated.status_code == 200 and response.json() == {"merged": True}
    assert [call.args[0][0].email.split(".", 1)[1] for call in delivery.queue_master_access.call_args_list] == [
        "source",
        "source",
    ]
    assert delivery.schedule_ready_nodes.call_count == 2
    assert before == after
    assert not any(statement.lstrip().startswith("update user_devices") for statement in statements)


def test_upgrade_marks_only_disabled_users_devices_and_preserves_last_seen():
    """Миграция переносит старые привязки без изменения истории."""
    import importlib.util
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import text

    path = Path(__file__).resolve().parents[1] / "app/db/migrations/versions/2704abcd0001_disabled_devices.py"
    spec = importlib.util.spec_from_file_location("disabled_devices_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE admins (id INTEGER PRIMARY KEY)"))
        conn.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY, status TEXT NOT NULL)"))
        conn.execute(
            text("CREATE TABLE user_devices (id INTEGER PRIMARY KEY, user_id INTEGER, status TEXT, last_seen TEXT)")
        )
        conn.execute(text("INSERT INTO users VALUES (1, 'disabled'), (2, 'active')"))
        conn.execute(
            text(
                "INSERT INTO user_devices VALUES (1,1,'active','old'), (2,1,'limited','old'), (3,1,'revoked','old'), (4,1,'unlinked','old'), (5,2,'active','old')"
            )
        )
        migration.op = Operations(MigrationContext.configure(conn))
        migration.upgrade()
        rows = conn.execute(text("SELECT status, last_seen FROM user_devices ORDER BY id")).all()
        assert rows == [
            ("disabled", "old"),
            ("disabled", "old"),
            ("revoked", "old"),
            ("unlinked", "old"),
            ("active", "old"),
        ]


def test_ambiguous_unknown_hwid_rejects_merge_without_disabling_source(db):
    """Две записи без HWID нельзя объединить автоматически."""
    from app.db import crud
    from app.db.models import User, UserDevice
    from app.models.user import UserStatus
    from app.services.user_device_merge import DeviceMergeAmbiguous, merge_devices

    source = db.query(User).filter_by(username="source").one()
    target = db.query(User).filter_by(username="target").one()
    now = datetime(2026, 1, 1)
    db.add_all(
        [
            UserDevice(user=source, hwid=crud.UNKNOWN_DEVICE_HWID, user_agent="App/1", first_seen=now, last_seen=now),
            UserDevice(user=target, hwid=crud.UNKNOWN_DEVICE_HWID, user_agent="App/1", first_seen=now, last_seen=now),
        ]
    )
    db.commit()
    with pytest.raises(DeviceMergeAmbiguous):
        merge_devices(db, bot_username="mybot", source_username="source", target_username="target")
    assert source.status == UserStatus.active
    assert db.query(UserDevice).filter_by(user_id=target.id).count() == 3


def test_merge_rejects_target_of_other_bot(db):
    """Нельзя объединить устройства пользователей разных ботов."""
    from app.db.models import Bot, User
    from app.services.user_device_merge import DeviceMergeForbidden, merge_devices

    target = db.query(User).filter_by(username="target").one()
    target.bot = Bot(username="another")
    db.commit()
    with pytest.raises(DeviceMergeForbidden):
        merge_devices(db, bot_username="mybot", source_username="source", target_username="target")


def test_downgrade_recalculates_devices_by_limit_and_preserves_history():
    """Откат раскладывает устройства по приоритету, не меняет last_seen."""
    import importlib.util
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import text

    path = Path(__file__).resolve().parents[1] / "app/db/migrations/versions/2704abcd0001_disabled_devices.py"
    spec = importlib.util.spec_from_file_location("disabled_devices_downgrade", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE admins (id INTEGER PRIMARY KEY)"))
        conn.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY, status TEXT NOT NULL, device_limit INTEGER)"))
        conn.execute(text("CREATE TABLE global_settings (key TEXT PRIMARY KEY, data JSON NOT NULL)"))
        conn.execute(
            text(
                "CREATE TABLE user_devices (id INTEGER PRIMARY KEY, user_id INTEGER, status TEXT, last_seen TEXT, first_seen TEXT, linked_at TEXT)"
            )
        )
        conn.execute(text("INSERT INTO global_settings VALUES ('panel', '{\"sub_device_limit_hard_mode\": true}')"))
        conn.execute(text("INSERT INTO users VALUES (1, 'disabled', 1), (2, 'disabled', NULL)"))
        conn.execute(
            text(
                "INSERT INTO user_devices VALUES (1,1,'active','old','2020-01-03',NULL), (2,1,'limited','old','2020-01-01',NULL), (3,1,'unlinked','old','2019-01-01',NULL), (4,2,'active','old','2020-01-02',NULL)"
            )
        )
        migration.op = Operations(MigrationContext.configure(conn))
        migration.upgrade()
        migration.downgrade()
        rows = conn.execute(text("SELECT status, last_seen FROM user_devices ORDER BY id")).all()
        assert rows == [("limited", "old"), ("active", "old"), ("unlinked", "old"), ("active", "old")]


def test_upgrade_batches_recheck_owner_status_and_lock_owners():
    """Повторная проверка не выключает устройства уже включённого владельца."""
    import importlib.util
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import event, select, text
    from sqlalchemy.dialects import mysql

    path = Path(__file__).resolve().parents[1] / "app/db/migrations/versions/2704abcd0001_disabled_devices.py"
    spec = importlib.util.spec_from_file_location("disabled_devices_batched", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    migration.BATCH_SIZE = 1
    assert "FOR UPDATE" in str(select(migration.users.c.id).with_for_update().compile(dialect=mysql.dialect()))
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE admins (id INTEGER PRIMARY KEY)"))
        conn.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY, status TEXT NOT NULL)"))
        conn.execute(
            text("CREATE TABLE user_devices (id INTEGER PRIMARY KEY, user_id INTEGER, status TEXT, last_seen TEXT)")
        )
        conn.execute(text("INSERT INTO users VALUES (1, 'disabled'), (2, 'disabled'), (3, 'disabled')"))
        conn.execute(
            text("INSERT INTO user_devices VALUES (1,1,'active','old'), (2,2,'limited','old'), (3,3,'active','old')")
        )
        selectors = []
        changed = []

        def intercept(connection, _cursor, statement, _parameters, _context, _executemany):
            sql = statement.lower().lstrip()
            if sql.startswith("select users.id"):
                selectors.append(statement)
            if sql.startswith("update user_devices") and not changed:
                changed.append(True)
                connection.execute(text("UPDATE users SET status = 'active' WHERE id = 1"))

        event.listen(conn, "before_cursor_execute", intercept)
        migration.op = Operations(MigrationContext.configure(conn))
        migration.upgrade()
        event.remove(conn, "before_cursor_execute", intercept)
        rows = conn.execute(text("SELECT status, last_seen FROM user_devices ORDER BY id")).all()
        assert rows == [("active", "old"), ("disabled", "old"), ("disabled", "old")]
        assert len(selectors) >= 3


def test_independent_disabled_source_blocks_new_target(db):
    from app.db.models import User
    from app.models.user import UserStatus
    from app.services.user_device_merge import DeviceMergeDisabled, merge_devices

    source = db.query(User).filter_by(username="source").one()
    target = db.query(User).filter_by(username="target").one()
    source.status = UserStatus.disabled
    db.commit()
    with pytest.raises(DeviceMergeDisabled):
        merge_devices(db, bot_username="mybot", source_username="source", target_username="target")
    assert target.status == UserStatus.active
    with pytest.raises(DeviceMergeDisabled) as failure:
        merge_devices(db, bot_username="mybot", source_username="source", target_username="target", moving_owner=True)
    assert failure.value.target.id == target.id
    assert target.status == UserStatus.disabled


def test_completed_merge_rejects_another_target(db):
    from app.db.models import User
    from app.services.user_device_merge import DeviceMergeDisabled, merge_devices

    source = db.query(User).filter_by(username="source").one()
    other = User(username="other", bot=source.bot)
    db.add(other)
    db.commit()
    merge_devices(db, bot_username="mybot", source_username="source", target_username="target")
    with pytest.raises(DeviceMergeDisabled):
        merge_devices(db, bot_username="mybot", source_username="source", target_username="other")


def test_owner_move_conflict_schedules_target_removal(db):
    import importlib.util
    from pathlib import Path
    from types import SimpleNamespace

    from fastapi import HTTPException

    from app.db.models import User
    from app.models.user import UserStatus
    from app.services import bot_access_delivery as delivery

    source = db.query(User).filter_by(username="source").one()
    target = db.query(User).filter_by(username="target").one()
    source.status = UserStatus.disabled
    db.commit()
    path = Path(__file__).resolve().parents[1] / "app/routers/user_device_merge.py"
    spec = importlib.util.spec_from_file_location("disabled_merge_router", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with pytest.raises(HTTPException) as error:
        module.merge_user_devices(
            module.DeviceMergeRequest(
                bot_username="mybot", source_username="source", target_username="target", moving_owner=True
            ),
            db,
            SimpleNamespace(),
        )
    assert error.value.status_code == 409
    delivery.queue_master_access.assert_called_once_with([delivery.describe_access(target)])
    assert target.status == UserStatus.disabled


def test_merge_rechecks_source_credit_even_if_owner_was_already_loaded(db):
    from sqlalchemy import text

    from app.db.models import User, UserDevice
    from app.models.user import UserStatus
    from app.services import user_device_merge as service

    source = db.query(User).filter_by(username="source").one()
    assert not source.bs_extra
    db.execute(text("UPDATE users SET bs_extra=1024 WHERE username='source'"))
    with pytest.raises(service.DeviceMergeExtraCredit):
        service.merge_devices(db, bot_username="mybot", source_username="source", target_username="target")
    assert source.status == UserStatus.active and source.bs_extra == 1024
    assert db.query(UserDevice).count() == 5


@pytest.mark.parametrize("moving_owner", [False, True])
def test_merge_records_disabled_user_for_offline_node(db, moving_owner):
    """Даже при недоступной ноде фиксируем доставку запрета вместе с переносом."""
    from app.db.models import BotAccessRevocation, Node, User
    from app.models.user import UserStatus
    from app.services import bot_access_delivery as delivery
    from app.services.user_device_merge import DeviceMergeDisabled, merge_devices

    source = db.query(User).filter_by(username="source").one()
    target = db.query(User).filter_by(username="target").one()
    if moving_owner:
        source.status = UserStatus.disabled
    db.add(Node(id=101, name="offline", address="127.0.0.1", port=62050, api_port=62051))
    db.commit()
    user = target if moving_owner else source
    change = delivery.describe_access(user)

    if moving_owner:
        with pytest.raises(DeviceMergeDisabled):
            merge_devices(
                db, bot_username="mybot", source_username="source", target_username="target", moving_owner=True
            )
    else:
        merge_devices(db, bot_username="mybot", source_username="source", target_username="target")
    with Session(db.get_bind()) as check:
        item = check.query(BotAccessRevocation).one()
        assert (item.node_id, item.user_id, item.bot_id, item.email) == (
            101,
            change.user_id,
            change.bot_id,
            change.email,
        )
        assert check.get(User, change.user_id).status == UserStatus.disabled
    delivery.queue_master_access.assert_called_once_with([change])
    delivery.schedule_ready_nodes.assert_called_once_with()


def test_merge_rollback_if_delivery_cannot_be_recorded(db, monkeypatch):
    from app.db.models import User, UserDevice
    from app.models.user import UserStatus
    from app.services import bot_access_delivery as delivery
    from app.services.user_device_merge import merge_devices

    monkeypatch.setattr(delivery, "record_users_access", MagicMock(side_effect=RuntimeError("delivery unavailable")))
    with pytest.raises(RuntimeError, match="delivery unavailable"):
        merge_devices(db, bot_username="mybot", source_username="source", target_username="target")
    db.rollback()
    source = db.query(User).filter_by(username="source").one()
    assert source.status == UserStatus.active
    assert source.device_merge_target_id is None
    assert db.query(UserDevice).filter_by(hwid="phone").one().user_id == source.id
    delivery.queue_master_access.assert_not_called()
    delivery.schedule_ready_nodes.assert_not_called()
