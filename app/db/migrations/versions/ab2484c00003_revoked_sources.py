"""Remember deleted external source identities to reject late pushes."""

import sqlalchemy as sa
from alembic import op

revision = "ab2484c00003"
down_revision = "ab2484c00002"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "bot_access_revoked_sources",
        sa.Column("source_bot_id", sa.BigInteger(), primary_key=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )


def downgrade():
    op.drop_table("bot_access_revoked_sources")
