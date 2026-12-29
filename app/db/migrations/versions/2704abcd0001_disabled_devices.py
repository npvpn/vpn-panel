"""Track mass disable operations and mark existing disabled users' devices."""

import json

import sqlalchemy as sa
from alembic import op

revision = "2704abcd0001"
down_revision = "2554abcd0003"
branch_labels = None
depends_on = None


BATCH_SIZE = 200

users = sa.table(
    "users", sa.column("id", sa.Integer), sa.column("status", sa.String), sa.column("device_limit", sa.Integer)
)
devices = sa.table(
    "user_devices",
    sa.column("id", sa.Integer),
    sa.column("user_id", sa.Integer),
    sa.column("status", sa.String),
    sa.column("last_seen"),
    sa.column("first_seen"),
    sa.column("linked_at"),
)
settings = sa.table("global_settings", sa.column("key", sa.String), sa.column("data", sa.JSON))


def _migrate_disabled_devices(conn) -> None:
    last_id = 0
    while True:
        owners = (
            conn.execute(
                sa.select(users.c.id)
                .where(users.c.id > last_id, users.c.status == "disabled")
                .order_by(users.c.id)
                .limit(BATCH_SIZE)
                .with_for_update()
            )
            .scalars()
            .all()
        )
        if not owners:
            return
        for user_id in owners:
            still_disabled = sa.exists(
                sa.select(sa.literal(1)).select_from(users).where(users.c.id == user_id, users.c.status == "disabled")
            )
            conn.execute(
                devices.update()
                .where(devices.c.user_id == user_id, devices.c.status.in_(("active", "limited")), still_disabled)
                .values(status="disabled", last_seen=devices.c.last_seen)
            )
        last_id = owners[-1]


def _restore_devices_for_old_version(conn) -> None:
    raw = conn.execute(sa.select(settings.c.data).where(settings.c.key == "panel")).scalar()
    if isinstance(raw, str):
        raw = json.loads(raw)
    hard_mode = bool(raw.get("sub_device_limit_hard_mode")) if isinstance(raw, dict) else False
    last_id = 0
    while True:
        owners = conn.execute(
            sa.select(users.c.id, users.c.device_limit)
            .where(
                users.c.id > last_id,
                sa.exists(
                    sa.select(sa.literal(1))
                    .select_from(devices)
                    .where(devices.c.user_id == users.c.id, devices.c.status == "disabled")
                ),
            )
            .order_by(users.c.id)
            .limit(BATCH_SIZE)
            .with_for_update()
        ).all()
        if not owners:
            return
        for user_id, limit in owners:
            device_ids = (
                conn.execute(
                    sa.select(devices.c.id)
                    .where(devices.c.user_id == user_id, devices.c.status.in_(("active", "limited", "disabled")))
                    .order_by(sa.func.coalesce(devices.c.linked_at, devices.c.first_seen), devices.c.id)
                    .with_for_update()
                )
                .scalars()
                .all()
            )
            for index, device_id in enumerate(device_ids):
                status = "limited" if hard_mode and limit and index >= limit else "active"
                conn.execute(
                    devices.update()
                    .where(devices.c.id == device_id, devices.c.user_id == user_id)
                    .values(status=status, last_seen=devices.c.last_seen)
                )
        last_id = owners[-1].id


def upgrade() -> None:
    op.create_table(
        "mass_disable_operations",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("admin_id", sa.Integer(), sa.ForeignKey("admins.id", ondelete="CASCADE"), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("completed", sa.Boolean(), nullable=False, server_default=sa.text("0")),
    )
    op.create_index("ix_mass_disable_operations_admin_id", "mass_disable_operations", ["admin_id"])
    op.add_column("users", sa.Column("device_merge_target_id", sa.Integer(), nullable=True))
    op.add_column("users", sa.Column("mass_disable_operation", sa.String(36), nullable=True))
    op.add_column("users", sa.Column("mass_disable_started_at", sa.DateTime(), nullable=True))
    op.add_column("users", sa.Column("mass_disable_previous_status", sa.String(16), nullable=True))
    op.create_index("ix_users_mass_disable_operation", "users", ["mass_disable_operation"])
    _migrate_disabled_devices(op.get_bind())


def downgrade() -> None:
    _restore_devices_for_old_version(op.get_bind())
    op.drop_index("ix_users_mass_disable_operation", table_name="users")
    op.drop_column("users", "mass_disable_previous_status")
    op.drop_column("users", "mass_disable_started_at")
    op.drop_column("users", "mass_disable_operation")
    op.drop_column("users", "device_merge_target_id")
    op.drop_index("ix_mass_disable_operations_admin_id", table_name="mass_disable_operations")
    op.drop_table("mass_disable_operations")
