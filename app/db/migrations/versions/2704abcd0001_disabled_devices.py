"""Track mass disable operations and mark existing disabled users' devices."""

import sqlalchemy as sa
from alembic import op

revision = "2704abcd0001"
down_revision = "2554abcd0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "mass_disable_operations",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("admin_id", sa.Integer(), sa.ForeignKey("admins.id", ondelete="CASCADE"), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("completed", sa.Boolean(), nullable=False, server_default=sa.text("0")),
    )
    op.create_index("ix_mass_disable_operations_admin_id", "mass_disable_operations", ["admin_id"])
    op.add_column("users", sa.Column("mass_disable_operation", sa.String(36), nullable=True))
    op.add_column("users", sa.Column("mass_disable_started_at", sa.DateTime(), nullable=True))
    op.add_column("users", sa.Column("mass_disable_previous_status", sa.String(16), nullable=True))
    op.create_index("ix_users_mass_disable_operation", "users", ["mass_disable_operation"])
    op.execute(
        "UPDATE user_devices SET status = 'disabled', last_seen = last_seen WHERE status IN ('active', 'limited') AND user_id IN (SELECT id FROM users WHERE status = 'disabled')"
    )


def downgrade() -> None:
    op.execute("UPDATE user_devices SET status = 'active', last_seen = last_seen WHERE status = 'disabled'")
    op.drop_index("ix_users_mass_disable_operation", table_name="users")
    op.drop_column("users", "mass_disable_previous_status")
    op.drop_column("users", "mass_disable_started_at")
    op.drop_column("users", "mass_disable_operation")
    op.drop_index("ix_mass_disable_operations_admin_id", table_name="mass_disable_operations")
    op.drop_table("mass_disable_operations")
