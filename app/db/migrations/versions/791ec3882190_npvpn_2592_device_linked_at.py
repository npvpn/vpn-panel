"""NPVPN-2592 device linked at

Revision ID: 791ec3882190
Revises: fad2204f2d98
Create Date: 2026-12-21 10:05:01.580407

"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

# revision identifiers, used by Alembic.
revision = "791ec3882190"
down_revision = "fad2204f2d98"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "user_devices",
        sa.Column("linked_at", sa.DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql"), nullable=True),
    )


def downgrade() -> None:
    # Older versions only know how to restore a manually removed HWID from revoked.
    op.execute("UPDATE user_devices SET status = 'revoked' WHERE status = 'unlinked'")
    op.drop_column("user_devices", "linked_at")
