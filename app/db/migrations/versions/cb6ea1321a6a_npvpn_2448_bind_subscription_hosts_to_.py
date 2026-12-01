"""NPVPN-2448 bind subscription hosts to managed routes

Revision ID: cb6ea1321a6a
Revises: a8341f4eff7c
Create Date: 2026-12-01 11:04:33.717115

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'cb6ea1321a6a'
down_revision = 'a8341f4eff7c'
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name == "sqlite":
        # Rebuilding hosts would invoke ON DELETE CASCADE on pins and rentals.
        op.execute("ALTER TABLE hosts ADD COLUMN managed_route_id INTEGER "
                   "REFERENCES managed_routes(id) ON DELETE RESTRICT")
    else:
        op.add_column("hosts", sa.Column("managed_route_id", sa.Integer(), nullable=True))
        op.create_foreign_key("fk_hosts_managed_route", "hosts", "managed_routes",
                              ["managed_route_id"], ["id"], ondelete="RESTRICT")
    op.create_index("ix_hosts_managed_route_id", "hosts", ["managed_route_id"])


def downgrade() -> None:
    if op.get_bind().dialect.name != "sqlite":
        op.drop_constraint("fk_hosts_managed_route", "hosts", type_="foreignkey")
    op.drop_index("ix_hosts_managed_route_id", table_name="hosts")
    op.drop_column("hosts", "managed_route_id")
