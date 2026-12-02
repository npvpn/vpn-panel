"""add managed inbound routes

Revision ID: a8341f4eff7c
Revises: 12d770d3c89d
Create Date: 2026-12-01 11:02:12.250962

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'a8341f4eff7c'
down_revision = '12d770d3c89d'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "managed_routes",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("entry_node_id", sa.Integer(), sa.ForeignKey("nodes.id"), nullable=False),
        sa.Column("entry_inbound_tag", sa.String(256, collation="utf8mb4_bin" if op.get_bind().dialect.name == "mysql" else None), nullable=False),
        sa.Column("listen_address", sa.String(45), nullable=False),
        sa.Column("listen_port", sa.Integer(), nullable=False),
        sa.Column("exit_node_id", sa.Integer(), sa.ForeignKey("nodes.id"), nullable=False),
        sa.Column("exit_inbound_tag", sa.String(256), nullable=False),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("node_revision", sa.Integer(), nullable=False),
        sa.Column("destination", sa.JSON()),
        sa.Column("previous", sa.JSON()),
        sa.Column("xray_excluded", sa.Boolean(), nullable=False),
        sa.Column("xray_exit_node_id", sa.Integer(), sa.ForeignKey("nodes.id"), index=True),
        sa.Column("xray_exit_tag", sa.String(256)),
        sa.Column("pending_operation_id", sa.String(36)),
        sa.Column("operation_id", sa.String(36)),
        sa.Column("detail", sa.String(1024)),
        sa.UniqueConstraint("entry_node_id", "entry_inbound_tag", name="uq_managed_route_inbound"),
        sqlite_autoincrement=True,
    )
    op.create_table(
        "managed_route_operations",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("route_id", sa.Integer(), sa.ForeignKey("managed_routes.id", ondelete="SET NULL"), nullable=True, index=True),
        sa.Column("command", sa.JSON(), nullable=False),
        sa.Column("destination", sa.JSON(), nullable=False),
        sa.Column("endpoint", sa.JSON(), nullable=False),
        sa.Column("operator", sa.String(256), nullable=False),
        sa.Column("prior_listener", sa.String(16)),
        sa.Column("node_revision", sa.Integer(), nullable=False),
        sa.Column("stage", sa.String(24), nullable=False),
        sa.Column("detail", sa.String(1024)),
    )


def downgrade() -> None:
    op.drop_table("managed_route_operations")
    op.drop_table("managed_routes")
