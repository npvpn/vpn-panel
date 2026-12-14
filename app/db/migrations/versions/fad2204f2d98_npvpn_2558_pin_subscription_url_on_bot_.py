"""NPVPN-2558 pin subscription URL on bot transfer

Revision ID: fad2204f2d98
Revises: 91a6737bad8e
Create Date: 2026-12-14 12:10:04.176424

"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "fad2204f2d98"
down_revision = "91a6737bad8e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("subscription_url_prefix_override", sa.String(length=512), nullable=True))
    op.add_column("users", sa.Column("subscription_bot_transfer_id", sa.String(length=36), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "subscription_bot_transfer_id")
    op.drop_column("users", "subscription_url_prefix_override")
