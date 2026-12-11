"""Preserve solo-panel access when the first external bot is registered."""

import sqlalchemy as sa
from alembic import op

revision = "ab2484c00001"
down_revision = "c2738fd48af8"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("bots", sa.Column("external_bot", sa.Boolean(), nullable=False, server_default=sa.text("0")))
    op.add_column("users", sa.Column("legacy_panel_access", sa.Boolean(), nullable=False, server_default=sa.text("0")))
    op.add_column("hosts", sa.Column("legacy_panel_access", sa.Boolean(), nullable=False, server_default=sa.text("0")))
    op.execute(
        "UPDATE bots SET external_bot = 1 WHERE api_token_hash IS NOT NULL OR api_token_pending_hash IS NOT NULL"
    )


def downgrade():
    op.drop_column("hosts", "legacy_panel_access")
    op.drop_column("users", "legacy_panel_access")
    op.drop_column("bots", "external_bot")
