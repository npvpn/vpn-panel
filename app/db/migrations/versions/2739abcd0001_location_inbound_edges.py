"""Preserve alternative paths to nested location members."""

import sqlalchemy as sa
from alembic import op

revision = "2739abcd0001"
down_revision = "2554abcd0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("location_memberships", sa.Column("inbound_edges", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("location_memberships", "inbound_edges")
