"""Проверки сериализации регистрации устройств на MySQL."""

from __future__ import annotations

import os
import sys
import threading
import types
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from uuid import uuid4

import pytest
from sqlalchemy import MetaData, create_engine, event, select, text
from sqlalchemy.orm import Session

_share_stub = types.ModuleType("app.subscription.share")
_share_stub.generate_v2ray_links = lambda *_args, **_kwargs: []
sys.modules.setdefault("app.subscription.share", _share_stub)

from app.db import crud  # noqa: E402
from app.db.base import Base  # noqa: E402
from app.db.models import User, UserDevice  # noqa: E402
from app.models.user import UserDeviceCreate, UserResponse  # noqa: E402
from app.subscription.user_info import resolve_device_limit_subscription_state  # noqa: E402

if sys.modules.get("app.subscription.share") is _share_stub:
    del sys.modules["app.subscription.share"]


@pytest.fixture
def mysql_engine():
    dsn = os.environ.get("TEST_MYSQL_DSN")
    if not dsn:
        pytest.skip("TEST_MYSQL_DSN is required")
    admin = create_engine(dsn)
    database = f"test_devices_{uuid4().hex}"
    with admin.begin() as connection:
        connection.execute(text(f"CREATE DATABASE `{database}`"))
    engine = create_engine(admin.url.set(database=database), isolation_level="REPEATABLE READ")
    try:
        metadata = MetaData()
        for table in Base.metadata.sorted_tables:
            table.to_metadata(metadata)
        for table in metadata.tables.values():
            for column in table.columns:
                if getattr(column.type, "collation", None) == "NOCASE":
                    column.type = column.type.copy()
                    column.type.collation = "utf8mb4_unicode_ci"
        metadata.create_all(engine)
        with Session(engine) as db:
            db.add(User(id=1, username="device_race", created_at=datetime.utcnow(), device_limit=1))
            db.commit()
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.execute(text(f"DROP DATABASE `{database}`"))
        admin.dispose()


@pytest.mark.parametrize("manual", [False, True])
def test_last_place_is_serialized_after_existing_snapshot(mysql_engine, manual):
    """Два запроса с уже открытым снимком не занимают последнее место одновременно."""
    if manual:
        with Session(mysql_engine) as db:
            db.add_all([UserDevice(user_id=1, hwid=str(i), status="revoked") for i in range(2)])
            db.commit()
    loaded = threading.Barrier(2)
    raced = threading.Barrier(2)
    failures = []
    outcomes = []

    def pause(_conn, _cursor, statement, _parameters, _context, _many):
        if (manual and statement.startswith("SELECT count(")) or (
            not manual and statement.startswith("INSERT INTO user_devices")
        ):
            try:
                raced.wait(timeout=1)
            except threading.BrokenBarrierError:
                pass

    event.listen(mysql_engine, "after_cursor_execute", pause)

    def register(index):
        try:
            with Session(mysql_engine, autoflush=False) as db:
                user = db.get(User, 1)
                loaded.wait(timeout=10)
                if manual:
                    try:
                        crud.create_user_device(db, user, UserDeviceCreate(hwid=str(index)), hard_mode=True)
                        outcomes.append(False)
                    except crud.UserDeviceLimitReachedError:
                        outcomes.append(True)
                else:
                    outcomes.append(
                        crud.register_subscription_device(
                            db, user, str(index), None, None, None, None, hard_mode=True, read_only_auth=True
                        ).over_limit
                    )
        except Exception as exc:
            failures.append(exc)

    threads = [threading.Thread(target=register, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert not any(thread.is_alive() for thread in threads)
    assert not failures, failures
    assert sorted(outcomes) == [False, True]
    with Session(mysql_engine) as db:
        assert len(db.scalars(select(UserDevice).where(UserDevice.status == "active")).all()) == 1


def test_different_owners_missing_devices_do_not_deadlock(mysql_engine):
    """Пустые диапазоны разных владельцев не приводят к отказу регистрации."""
    with Session(mysql_engine) as db:
        db.add(User(id=2, username="device_race_2", created_at=datetime.utcnow(), device_limit=1))
        db.commit()
    barrier = threading.Barrier(2)
    failures = []
    calls = threading.local()

    def pause(_conn, _cursor, statement, _parameters, _context, _many):
        if "FROM user_devices" in statement and "FOR UPDATE" in statement and not getattr(calls, "paused", False):
            calls.paused = True
            barrier.wait(timeout=10)

    event.listen(mysql_engine, "after_cursor_execute", pause)

    def register(user_id):
        try:
            with Session(mysql_engine, autoflush=False) as db:
                crud.register_subscription_device(
                    db, db.get(User, user_id), str(user_id), None, None, None, None, hard_mode=True, read_only_auth=True
                )
        except Exception as exc:
            failures.append(exc)

    threads = [threading.Thread(target=register, args=(i,)) for i in (1, 2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert not any(thread.is_alive() for thread in threads)
    assert not failures, failures


def test_unsupported_client_releases_owner_lock(mysql_engine):
    """Открытая сессия неподдерживаемого клиента не блокирует обновление пользователя."""
    with Session(mysql_engine) as db:
        db.add(UserDevice(user_id=1, hwid=crud.UNKNOWN_DEVICE_HWID, status="active", user_agent="Happ/1"))
        db.commit()
    with Session(mysql_engine, autoflush=False) as first, Session(mysql_engine) as second:
        assert crud.register_subscription_device(
            first, first.get(User, 1), None, None, None, None, "other/1", hard_mode=True, read_only_auth=True
        ).unsupported
        second.execute(text("SET innodb_lock_wait_timeout = 1"))
        second.execute(text("UPDATE users SET device_limit = 2 WHERE id = 1"))
        second.commit()


def test_unlinked_and_limited_compete_for_one_vacancy(mysql_engine):
    with Session(mysql_engine) as db:
        db.add_all([UserDevice(user_id=1, hwid=name, status=name) for name in ("limited", "unlinked")])
        db.commit()
    loaded = threading.Barrier(2)

    def refresh(name):
        with Session(mysql_engine, autoflush=False) as db:
            user = db.get(User, 1)
            loaded.wait(timeout=10)
            return crud.register_subscription_device(
                db, user, name, None, None, None, None, hard_mode=True, read_only_auth=True
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(refresh, ("limited", "unlinked")))
    with Session(mysql_engine) as db:
        statuses = dict(db.execute(select(UserDevice.hwid, UserDevice.status)).all())
    assert sorted(result.over_limit for result in results) == [False, True]
    for name, result in zip(("limited", "unlinked"), results, strict=True):
        assert statuses[name] == (name if result.over_limit else "active")


def test_only_first_client_can_take_unlinked_unknown_device(mysql_engine):
    """Два разных клиента без HWID видят отвязку, но только первый получает привязку."""
    with Session(mysql_engine) as db:
        db.add(UserDevice(user_id=1, hwid=crud.UNKNOWN_DEVICE_HWID, status="unlinked", user_agent="OldApp/1"))
        db.commit()

    loaded = threading.Barrier(2)

    def refresh(agent):
        with Session(mysql_engine, autoflush=False) as db:
            user = db.get(User, 1)
            device = db.query(UserDevice).one()
            assert device.status == "unlinked"
            loaded.wait(timeout=10)
            result = crud.register_subscription_device(
                db, user, None, None, None, None, agent, hard_mode=True, read_only_auth=True
            )
            return agent, result

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = dict(pool.map(refresh, ("FirstApp/1", "SecondApp/2")))
    with Session(mysql_engine) as db:
        current = db.query(UserDevice).one()
        assert current.status == "active"
        assert results.pop(current.user_agent) == crud.DeviceRegistration()
        assert list(results.values()) == [crud.DeviceRegistration(unsupported=True)]


@pytest.mark.parametrize("hwid", ["phone", None])
def test_active_refresh_does_not_wait_for_busy_traffic_row(mysql_engine, hwid):
    """Фоновый учёт трафика удерживает users, но действующий клиент получает конфиг."""
    key = hwid or crud.UNKNOWN_DEVICE_HWID
    with Session(mysql_engine) as seed:
        seed.add(UserDevice(user_id=1, hwid=key, status="active", user_agent="Client/1"))
        seed.commit()

    @event.listens_for(mysql_engine, "checkout")
    def short_timeout(connection, *_args):
        with connection.cursor() as cursor:
            cursor.execute("SET SESSION innodb_lock_wait_timeout = 1")

    with Session(mysql_engine) as traffic, Session(mysql_engine, autoflush=False) as refresh:
        traffic.execute(text("UPDATE users SET used_traffic = used_traffic + 1 WHERE id = 1"))
        owner = refresh.get(User, 1)
        user = UserResponse.model_construct()
        result = resolve_device_limit_subscription_state(
            user,
            refresh,
            owner,
            False,
            False,
            {"sub_device_limit_hard_mode": True},
            x_hwid=hwid,
            x_device_os="Android",
            x_ver_os="15",
            x_device_model="Pixel",
            user_agent="Client/1",
            client_ip="192.0.2.1",
        )
        assert result == (user, False, False, False)
        assert traffic.in_transaction()

    with Session(mysql_engine) as verify:
        device = verify.query(UserDevice).one()
        assert (device.status, device.last_ip, device.ver_os) == ("active", "192.0.2.1", "15")


@pytest.mark.parametrize("change", ["limit", "soft_limit", "reset", "rebound"])
def test_active_refresh_rechecks_admission_after_old_snapshot(mysql_engine, change):
    """Запрос открыл старый снимок до понижения тарифа, сброса или повторной привязки."""
    with Session(mysql_engine) as seed:
        owner = seed.get(User, 1)
        owner.device_limit = 2
        owner.subscription_token = "old"
        seed.add_all(
            [
                UserDevice(user_id=1, hwid="first", first_seen=datetime(2026, 1, 1)),
                UserDevice(user_id=1, hwid="second", first_seen=datetime(2026, 1, 2), device_model="before"),
            ]
        )
        seed.commit()

    with Session(mysql_engine, autoflush=False) as refresh:
        owner = refresh.get(User, 1)
        device = refresh.query(UserDevice).filter_by(hwid="second").one()
        assert owner.device_limit == 2 and device.status == "active"
        with Session(mysql_engine) as other:
            latest = other.get(User, 1)
            if change in ("limit", "soft_limit"):
                latest.device_limit = 1
            else:
                latest.subscription_token = "new"
                latest.sub_revoked_at = datetime.utcnow()
                other.query(UserDevice).update({"status": "revoked"})
            other.commit()
            if change == "rebound":
                crud.register_subscription_device(
                    other, latest, "second", None, None, "new client", "Client/2", hard_mode=True, read_only_auth=True
                )

        def refresh_old():
            return crud.register_subscription_device(
                refresh,
                owner,
                "second",
                None,
                None,
                "old client",
                "Client/1",
                hard_mode=change != "soft_limit",
                read_only_auth=True,
            )

        if change == "limit":
            assert refresh_old().full_stub
            assert device.status == "limited"
        elif change == "soft_limit":
            assert refresh_old() == crud.DeviceRegistration(over_limit=True)
            assert device.status == "active"
        else:
            with pytest.raises(crud.SubscriptionChanged):
                refresh_old()
            with Session(mysql_engine) as check:
                second = check.query(UserDevice).filter_by(hwid="second").one()
                assert (second.status, second.device_model) == (
                    ("active", "new client") if change == "rebound" else ("revoked", "before")
                )


def test_failed_registration_does_not_commit_flushed_writes(mysql_engine):
    """CRUD не должен фиксировать чужую транзакцию до успешной регистрации."""
    with Session(mysql_engine) as db:
        owner = db.get(User, 1)
        owner.device_limit = 5
        db.flush()

        @event.listens_for(mysql_engine, "before_cursor_execute")
        def fail_device_read(_conn, _cursor, statement, _parameters, _context, _many):
            if "FROM user_devices" in statement:
                raise RuntimeError("device read failed")

        with pytest.raises(RuntimeError, match="device read failed"):
            crud.register_subscription_device(db, owner, "phone", None, None, None, None, hard_mode=True)
        db.rollback()

    with Session(mysql_engine) as check:
        assert check.get(User, 1).device_limit == 1


@pytest.mark.parametrize("deadlock_once", [False, True])
def test_link_reset_and_rebind_immediately_before_active_device_lock(mysql_engine, deadlock_once):
    """Даже при повторе первый снимок должен открыться после блокировки устройства."""
    from sqlalchemy.exc import OperationalError

    with Session(mysql_engine) as seed:
        seed.get(User, 1).subscription_token = "old"
        seed.add(UserDevice(user_id=1, hwid="phone", status="active", device_model="original"))
        seed.commit()

    attempts = 0

    @event.listens_for(mysql_engine, "before_cursor_execute")
    def rebind_before_lock(_conn, _cursor, statement, _parameters, _context, _many):
        nonlocal attempts
        if "FROM user_devices" not in statement or "FOR UPDATE" not in statement:
            return
        attempts += 1
        if deadlock_once and attempts == 1:
            raise OperationalError(statement, {}, Exception(1213, "deadlock"))
        with Session(mysql_engine) as other:
            owner = other.get(User, 1)
            owner.subscription_token = "new"
            owner.sub_revoked_at = datetime.utcnow()
            other.query(UserDevice).update({"status": "revoked"})
            other.commit()
            other.query(UserDevice).update({"status": "active", "device_model": "new client"})
            other.commit()

    with Session(mysql_engine) as refresh:
        owner = refresh.get(User, 1)
        with pytest.raises(crud.SubscriptionChanged):
            crud.register_subscription_device(
                refresh, owner, "phone", None, None, "old client", None, hard_mode=True, read_only_auth=True
            )
    assert attempts == (2 if deadlock_once else 1)
    with Session(mysql_engine) as verify:
        assert verify.query(UserDevice).one().device_model == "new client"


def test_disabled_device_migration_round_trip(mysql_engine):
    """MySQL сохраняет индекс внешнего ключа до удаления таблицы операций."""
    import runpy
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "app/db/migrations/versions/2704abcd0001_disabled_devices.py")
    )
    seen = datetime(2026, 1, 1)
    with Session(mysql_engine) as db:
        db.add(UserDevice(user_id=1, hwid="old", status="disabled", last_seen=seen))
        db.execute(text("UPDATE users SET status = 'disabled' WHERE id = 1"))
        db.commit()
    with mysql_engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        for action, expected in (("downgrade", "active"), ("upgrade", "disabled")):
            migration[action]()
            assert conn.execute(text("SELECT status, last_seen FROM user_devices")).one() == (expected, seen)
