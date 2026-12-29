"""Location-scoped restrictions, separate from legacy IP webhooks."""

from alembic import op
from sqlalchemy import JSON, BigInteger, Column, DateTime, ForeignKey, Integer, String
from sqlalchemy.dialects.mysql import DATETIME as MySQLDateTime

revision = "2554abcd0001"
down_revision = "fad2204f2d98"


def upgrade():
    op.create_table(
        "torrent_identities",
        Column("user_id", Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        Column("host_id", Integer, ForeignKey("hosts.id", ondelete="CASCADE"), primary_key=True),
        Column("route_key", String(64), primary_key=True),
        Column("uuid", String(36), nullable=False, unique=True),
        Column("email", String(48), nullable=False, unique=True),
    )
    op.create_table(
        "torrent_events",
        Column("node_id", Integer, primary_key=True),
        Column("event_id", String(36), primary_key=True),
        Column("generation", String(64), nullable=False),
        Column("observed_at", DateTime, nullable=False, index=True),
        Column("reason", String(16), nullable=False),
        Column("result", String(64), nullable=False),
        Column("user_id", Integer),
        Column("host_id", Integer),
    )
    op.create_table(
        "torrent_restrictions",
        Column("user_id", Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        Column("host_id", Integer, ForeignKey("hosts.id", ondelete="CASCADE"), primary_key=True),
        Column("blocked_until", DateTime().with_variant(MySQLDateTime(fsp=6), "mysql"), nullable=False),
        Column("disconnect_until", BigInteger, nullable=True),
        Column("revision", Integer, nullable=False),
        Column("targets", JSON, nullable=False),
        Column("state", String(24), nullable=False),
        Column("reason", String(16), nullable=False),
    )


def downgrade():
    op.drop_table("torrent_restrictions")
    op.drop_table("torrent_events")
    op.drop_table("torrent_identities")
