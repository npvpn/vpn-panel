"""Совместимость миграции времени последней привязки с существующей базой."""

from __future__ import annotations

from datetime import datetime
from io import StringIO

import pytest
import sqlalchemy as sa
from alembic import command
from sqlalchemy.dialects import mysql

import config as panel_config
from tests.test_migrations_fresh_sqlite import alembic_cfg as alembic_cfg

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

PREVIOUS_REVISION = "fad2204f2d98"
LINKED_AT_REVISION = "791ec3882190"


def test_linked_at_migration_preserves_existing_devices(alembic_cfg):
    command.upgrade(alembic_cfg, PREVIOUS_REVISION)
    engine = sa.create_engine(alembic_cfg.attributes["db_url"])
    try:
        legacy_query = sa.text("SELECT * FROM user_devices ORDER BY id")
        with engine.begin() as conn:
            conn.execute(sa.text("INSERT INTO users (id, username, status) VALUES (10, 'device-owner', 'active')"))
            conn.execute(
                sa.text("""
                    INSERT INTO user_devices (id, user_id, hwid, status, first_seen, device_model)
                    VALUES (1, 10, 'hwid-1', 'active', '2026-10-01 10:00:00', 'first phone'),
                           (2, 10, 'hwid-2', 'limited', '2026-10-02 10:00:00', 'tablet'),
                           (3, 10, 'hwid-3', 'revoked', '2026-10-03 10:00:00', 'second phone')
                    """)
            )
            legacy_rows = [dict(row) for row in conn.execute(legacy_query).mappings()]

        command.upgrade(alembic_cfg, LINKED_AT_REVISION)

        columns = {column["name"]: column for column in sa.inspect(engine).get_columns("user_devices")}
        assert "linked_at" in columns
        assert columns["linked_at"]["nullable"] is True
        assert columns["linked_at"]["default"] is None
        with engine.connect() as conn:
            rows = [dict(row) for row in conn.execute(legacy_query).mappings()]
        assert rows == [dict(row, linked_at=None) for row in legacy_rows]

        from app.db.models import UserDevice

        linked_at = datetime(2026, 12, 21, 10, 0, 0, 123456)
        with engine.begin() as conn:
            conn.execute(
                sa.update(UserDevice)
                .where(UserDevice.id == 1)
                .values(linked_at=linked_at, last_seen=UserDevice.last_seen)
            )
            assert conn.scalar(sa.select(UserDevice.linked_at).where(UserDevice.id == 1)) == linked_at
            conn.execute(sa.text("UPDATE user_devices SET status = 'unlinked' WHERE id = 1"))

        command.downgrade(alembic_cfg, PREVIOUS_REVISION)

        assert "linked_at" not in {column["name"] for column in sa.inspect(engine).get_columns("user_devices")}
        with engine.connect() as conn:
            rows = [dict(row) for row in conn.execute(legacy_query).mappings()]
        assert rows == [dict(legacy_rows[0], status="revoked"), *legacy_rows[1:]]
    finally:
        engine.dispose()


def test_linked_at_migration_uses_mysql_microseconds(alembic_cfg, monkeypatch):
    monkeypatch.setattr(panel_config, "SQLALCHEMY_DATABASE_URL", "mysql+pymysql://localhost/panel")
    output = StringIO()
    alembic_cfg.output_buffer = output

    command.upgrade(alembic_cfg, f"{PREVIOUS_REVISION}:{LINKED_AT_REVISION}", sql=True)

    assert "ALTER TABLE user_devices ADD COLUMN linked_at DATETIME(6);" in output.getvalue()


def test_linked_at_model_uses_nullable_mysql_microseconds(alembic_cfg):
    from app.db.models import UserDevice

    assert "linked_at" in UserDevice.__table__.c
    linked_at = UserDevice.__table__.c.linked_at
    assert linked_at.nullable is True
    assert linked_at.default is None
    assert linked_at.server_default is None
    assert linked_at.type.compile(dialect=mysql.dialect()) == "DATETIME(6)"
