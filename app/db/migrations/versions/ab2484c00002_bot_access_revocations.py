"""Persist Xray node revocation delivery across panel restarts."""

import sqlalchemy as sa
from alembic import op

revision = "ab2484c00002"
down_revision = "ab2484c00001"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "bot_access_revocations",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("node_id", sa.Integer(), sa.ForeignKey("nodes.id", ondelete="CASCADE"), nullable=False),
        sa.Column("bot_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("email", sa.String(100), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("attempted_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("node_id", "user_id", "email", name="uq_bot_access_revocation_target"),
    )
    op.create_index("ix_bot_access_revocations_node_id", "bot_access_revocations", ["node_id"])


def downgrade():
    op.drop_index("ix_bot_access_revocations_node_id", table_name="bot_access_revocations")
    op.drop_table("bot_access_revocations")
