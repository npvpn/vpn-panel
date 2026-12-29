from __future__ import annotations

import sys
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path
from runpy import run_path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

_share_stub = types.ModuleType("app.subscription.share")
_share_stub.generate_v2ray_links = lambda *_args, **_kwargs: []
sys.modules.setdefault("app.subscription.share", _share_stub)

from app.db import get_db
from app.db.base import Base
from app.db.models import ProxyHost, TorrentRestriction, User
from app.models.admin import Admin

if sys.modules.get("app.subscription.share") is _share_stub:
    del sys.modules["app.subscription.share"]


@pytest.fixture
def engine():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all(User(id=i, username=f"user-{i}") for i in range(1, 103))
        db.add_all(ProxyHost(id=i, remark=f"location-{i}", address="edge", inbound_tag="entry") for i in (1, 2))
        db.add_all(
            TorrentRestriction(
                user_id=user_id,
                host_id=host_id,
                blocked_until=datetime(2026, 12, 31),
                revision=1,
                reason="TORRENT",
                state="applied",
                targets=[],
            )
            for user_id, host_id in [(1, 2), *((i, 1) for i in range(102, 0, -1))]
        )
        db.commit()
    yield engine
    engine.dispose()


@pytest.fixture
def client(engine):
    router_path = Path(__file__).parents[1] / "app/routers/torrent_block.py"
    router = run_path(str(router_path))["router"]
    app = FastAPI()
    app.include_router(router)

    def session():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = session
    app.dependency_overrides[Admin.check_sudo_admin] = lambda: Admin(username="operator", is_sudo=True)
    with TestClient(app) as http:
        yield http


def test_restrictions_can_page_past_first_hundred_with_equal_expiry(client):
    """Записи с одинаковым сроком имеют устойчивый порядок на границе страниц."""
    first = client.get("/api/torrent-restrictions")
    second = client.get("/api/torrent-restrictions", params={"offset": 100, "limit": 2})

    assert first.status_code == second.status_code == 200
    first_keys = [(row["user_id"], row["host_id"]) for row in first.json()]
    second_keys = [(row["user_id"], row["host_id"]) for row in second.json()]
    assert first_keys == [(1, 1), (1, 2), *((i, 1) for i in range(2, 100))]
    assert second_keys == [(100, 1), (101, 1)]
    assert second.json()[0]["user"] == "user-100"


@pytest.mark.parametrize("params", [{"offset": -1}, {"limit": 0}, {"limit": 101}])
def test_restrictions_reject_invalid_page_parameters(client, params):
    assert client.get("/api/torrent-restrictions", params=params).status_code == 422


def test_manual_release_rechecks_disconnect_deadline_in_locked_row(engine):
    """Ранее загруженная запись не скрывает начавшееся завершение TCP."""
    from app.services.torrent_restrictions import TorrentRestrictionConflict, release_restriction

    with Session(engine) as operator:
        cached = operator.get(TorrentRestriction, (1, 1))
        assert cached.disconnect_until is None
        with Session(engine) as worker:
            row = worker.get(TorrentRestriction, (1, 1))
            row.disconnect_until = int((datetime.now(UTC) + timedelta(minutes=1)).timestamp())
            worker.commit()

        with pytest.raises(TorrentRestrictionConflict, match="TCP disconnect in progress"):
            release_restriction(operator, user_id=1, host_id=1, revision=1)

        assert not operator.in_transaction()
        assert cached.revision == 1
        assert cached.state == "applied"


def test_journal_migration_preserves_existing_restrictions_and_downgrade():
    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = run_path("app/db/migrations/versions/2554abcd0002_torrent_history.py")
    with create_engine("sqlite://").begin() as conn:
        for statement in (
            "CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT)",
            "CREATE TABLE hosts (id INTEGER PRIMARY KEY, remark TEXT)",
            "CREATE TABLE torrent_restrictions (user_id INTEGER, host_id INTEGER, reason TEXT, blocked_until DATETIME)",
            "INSERT INTO users VALUES (1, 'alice')",
            "INSERT INTO hosts VALUES (23, 'Finland')",
            "INSERT INTO torrent_restrictions VALUES (1, 23, 'BOTNET', '2026-12-15 01:00:00')",
        ):
            conn.exec_driver_sql(statement)
        with Operations.context(MigrationContext.configure(conn)):
            migration["upgrade"]()
            assert conn.exec_driver_sql(
                "SELECT username, location, started_at, until FROM torrent_history h "
                "JOIN torrent_restrictions r ON h.id=r.history_id"
            ).one() == ("alice", "Finland", None, "2026-12-15 01:00:00")
            migration["downgrade"]()
            assert "torrent_history" not in sa.inspect(conn).get_table_names()
            assert conn.exec_driver_sql("SELECT * FROM torrent_restrictions").one() == (
                1,
                23,
                "BOTNET",
                "2026-12-15 01:00:00",
            )


def test_journal_default_page_and_history_survive_removal(client, engine):
    from app.db.models import TorrentHistory

    with Session(engine) as db:
        for i in range(12):
            start = datetime(2026, 12, 1) + timedelta(days=i)
            db.add(
                TorrentHistory(
                    id=f"ban-{i}",
                    user_id=1,
                    host_id=1,
                    username="user-1",
                    location="location-1",
                    reason="TORRENT",
                    sort_at=start,
                    started_at=start,
                    until=start + timedelta(hours=1),
                )
            )
        db.commit()
        db.query(TorrentRestriction).delete()
        db.query(ProxyHost).delete()
        db.query(User).delete()
        db.commit()

    first = client.get("/api/torrent-journal").json()
    assert [r["id"] for r in first] == [f"ban-{i}" for i in range(11, 1, -1)]
    assert all(r["state"] == "archived" and r["revision"] is None for r in first)
    assert [r["id"] for r in client.get("/api/torrent-journal?offset=10").json()] == ["ban-1", "ban-0"]
