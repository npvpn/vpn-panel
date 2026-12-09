"""add cascade route exit address

Revision ID: 91a6737bad8e
Revises: c2738fd48af8
Create Date: 2026-12-09 20:13:32.096892

"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "91a6737bad8e"
down_revision = "c2738fd48af8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("cascade_routes", sa.Column("exit_address", sa.String(254), nullable=True))


def downgrade() -> None:
    op.drop_column("cascade_routes", "exit_address")
