"""npvpn 2484 pending bot access token

Revision ID: c2738fd48af8
Revises: d3edadd12043
Create Date: 2026-12-03 16:24:31.996712

"""
import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision = "c2738fd48af8"
down_revision = "d3edadd12043"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("bots") as batch_op:
        batch_op.add_column(sa.Column("api_token_pending_hash", sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column("api_token_rotation_id", sa.String(length=128), nullable=True))
        batch_op.add_column(sa.Column("api_token_pending_expires_at", sa.DateTime(), nullable=True))
        batch_op.create_index("ix_bots_api_token_pending_hash", ["api_token_pending_hash"])


def downgrade() -> None:
    with op.batch_alter_table("bots") as batch_op:
        batch_op.drop_index("ix_bots_api_token_pending_hash")
        batch_op.drop_column("api_token_pending_expires_at")
        batch_op.drop_column("api_token_rotation_id")
        batch_op.drop_column("api_token_pending_hash")
