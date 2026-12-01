"""NPVPN-2461 pending node deletion

Revision ID: a2eb6a1de461
Revises: b4f7e12a9c68
Create Date: 2026-11-30 10:40:59.226479

"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "a2eb6a1de461"
down_revision = "b4f7e12a9c68"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("nodes") as batch_op:
        batch_op.add_column(sa.Column("deletion_pending", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    with op.batch_alter_table("nodes") as batch_op:
        batch_op.drop_column("deletion_pending")
