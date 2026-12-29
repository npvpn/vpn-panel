"""Existing direct memberships survive the nested location migration."""

import sqlalchemy as sa
from alembic import command

from tests.test_migrations_fresh_sqlite import alembic_cfg as alembic_cfg


def test_location_inbound_upgrade_and_downgrade(alembic_cfg):
    command.upgrade(alembic_cfg, "2554abcd0003")
    engine = sa.create_engine(alembic_cfg.attributes["db_url"])
    with engine.begin() as conn:
        conn.execute(
            sa.text("""
            INSERT INTO location_memberships
            (bot_id, host_id, source_host_id, address, remark, source_name, inbound,
             source_inbound, composite, valid_from)
            VALUES (1, 2, 3, 'server.example', 'Auto', 'NL', 'a', 'c', 1, '2026-11-22')
        """)
        )
    command.upgrade(alembic_cfg, "2739abcd0001")
    with engine.connect() as conn:
        assert conn.execute(sa.text("SELECT source_host_id, inbound_edges FROM location_memberships")).one() == (
            3,
            None,
        )
    command.downgrade(alembic_cfg, "2554abcd0003")
    assert "inbound_edges" not in {col["name"] for col in sa.inspect(engine).get_columns("location_memberships")}
    with engine.connect() as conn:
        assert conn.execute(sa.text("SELECT source_host_id FROM location_memberships")).scalar_one() == 3
