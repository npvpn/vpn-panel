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
from app.models.user import UserDeviceCreate  # noqa: E402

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
                            db, user, str(index), None, None, None, None, hard_mode=True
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
                    db, db.get(User, user_id), str(user_id), None, None, None, None, hard_mode=True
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
            first, first.get(User, 1), None, None, None, None, "other/1", hard_mode=True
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
            return crud.register_subscription_device(db, user, name, None, None, None, None, hard_mode=True)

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
            result = crud.register_subscription_device(db, user, None, None, None, None, agent, hard_mode=True)
            return agent, result

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = dict(pool.map(refresh, ("FirstApp/1", "SecondApp/2")))
    with Session(mysql_engine) as db:
        current = db.query(UserDevice).one()
        assert current.status == "active"
        assert results.pop(current.user_agent) == crud.DeviceRegistration()
        assert list(results.values()) == [crud.DeviceRegistration(unsupported=True)]
