"""Preserve individual restrictions independently of mutable user and host records."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import DATETIME

revision = "2554abcd0002"
down_revision = "2554abcd0001"


def upgrade():
    timestamp = sa.DateTime().with_variant(DATETIME(fsp=6), "mysql")
    history = op.create_table(
        "torrent_history",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("user_id", sa.Integer, nullable=False),
        sa.Column("host_id", sa.Integer, nullable=False),
        sa.Column("username", sa.String(64), nullable=False),
        sa.Column("location", sa.String(256), nullable=False),
        sa.Column("reason", sa.String(16), nullable=False),
        sa.Column("sort_at", timestamp, nullable=False),
        sa.Column("started_at", timestamp),
        sa.Column("until", timestamp, nullable=False),
        sa.Column("released_at", timestamp),
    )
    op.create_index("ix_torrent_history_sort", "torrent_history", ["sort_at", "id"])
    op.add_column("torrent_restrictions", sa.Column("history_id", sa.String(36)))
    op.create_index("ix_torrent_restrictions_history_id", "torrent_restrictions", ["history_id"], unique=True)
    # The old table only records the latest effective deadline for a pair.
    r = sa.table(
        "torrent_restrictions", *(sa.column(k) for k in ("user_id", "host_id", "reason", "blocked_until", "history_id"))
    )
    u = sa.table("users", sa.column("id"), sa.column("username"))
    h = sa.table("hosts", sa.column("id"), sa.column("remark"))
    key = sa.cast(r.c.user_id, sa.String(16)) + ":" + sa.cast(r.c.host_id, sa.String(16))
    op.execute(r.update().values(history_id=key))
    op.execute(
        history.insert().from_select(
            ["id", "user_id", "host_id", "username", "location", "reason", "until", "sort_at"],
            sa.select(
                r.c.history_id,
                r.c.user_id,
                r.c.host_id,
                sa.func.coalesce(u.c.username, ""),
                h.c.remark,
                r.c.reason,
                r.c.blocked_until,
                r.c.blocked_until,
            ).select_from(r.join(u, u.c.id == r.c.user_id).join(h, h.c.id == r.c.host_id)),
        )
    )


def downgrade():
    op.drop_index("ix_torrent_restrictions_history_id", table_name="torrent_restrictions")
    op.drop_column("torrent_restrictions", "history_id")
    op.drop_table("torrent_history")
