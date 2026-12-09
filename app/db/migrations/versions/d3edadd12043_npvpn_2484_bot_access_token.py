"""npvpn 2484 bot access token

Revision ID: d3edadd12043
Revises: f22701ac1401
Create Date: 2026-12-03 12:25:34.771716

"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "d3edadd12043"
down_revision = "f22701ac1401"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("bots") as batch_op:
        batch_op.add_column(sa.Column("api_token_hash", sa.String(length=64), nullable=True))
        batch_op.create_unique_constraint("uq_bots_api_token_hash", ["api_token_hash"])


def downgrade() -> None:
    with op.batch_alter_table("bots") as batch_op:
        batch_op.drop_constraint("uq_bots_api_token_hash", type_="unique")
        batch_op.drop_column("api_token_hash")
