"""Add Alert asset_category column for Category #1-#4 alert isolation.

Revision ID: 20261202_0003
Revises: 20261201_0002
Create Date: 2026-12-02 19:14:00+05:30
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "20261202_0003"
down_revision = "20261201_0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "alerts" in inspector.get_table_names():
        existing_cols = {c["name"] for c in inspector.get_columns("alerts")}
        if "asset_category" not in existing_cols:
            op.add_column(
                "alerts",
                sa.Column("asset_category", sa.String(length=20), server_default="EQUITY", nullable=False),
            )
        existing_indexes = {idx["name"] for idx in inspector.get_indexes("alerts")}
        if "ix_alerts_asset_category" not in existing_indexes:
            op.create_index("ix_alerts_asset_category", "alerts", ["asset_category"], unique=False)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "alerts" in inspector.get_table_names():
        existing_indexes = {idx["name"] for idx in inspector.get_indexes("alerts")}
        if "ix_alerts_asset_category" in existing_indexes:
            op.drop_index("ix_alerts_asset_category", table_name="alerts")
        existing_cols = {c["name"] for c in inspector.get_columns("alerts")}
        if "asset_category" in existing_cols:
            op.drop_column("alerts", "asset_category")
