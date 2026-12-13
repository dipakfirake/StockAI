"""Phase 2 schema extensions: multi-leg F&O paper trades & options IV skew/term metrics.

Revision ID: 20261210_0005
Revises: 20261208_0004
Create Date: 2026-12-10 14:00:00+05:30
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "20261210_0005"
down_revision = "20261208_0004"
branch_labels = None
depends_on = None


def _ensure_column(inspector: sa.Inspector, table: str, column: sa.Column) -> None:
    if table in inspector.get_table_names():
        existing = {c["name"] for c in inspector.get_columns(table)}
        if column.name not in existing:
            op.add_column(table, column)


def _drop_column_if_exists(inspector: sa.Inspector, table: str, col_name: str) -> None:
    if table in inspector.get_table_names():
        existing = {c["name"] for c in inspector.get_columns(table)}
        if col_name in existing:
            op.drop_column(table, col_name)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    dialect = bind.dialect.name if bind is not None else "postgresql"

    if "paper_trades" in inspector.get_table_names():
        if dialect == "postgresql":
            op.execute("ALTER TABLE paper_trades ALTER COLUMN symbol TYPE VARCHAR(64)")
            op.execute("ALTER TABLE paper_trades ALTER COLUMN product_type TYPE VARCHAR(16)")

        uuid_type = postgresql.UUID(as_uuid=True) if dialect == "postgresql" else sa.String(length=36)
        for col in (
            sa.Column("instrument_type", sa.String(length=16), server_default="EQUITY", nullable=False),
            sa.Column("underlying", sa.String(length=30), nullable=True),
            sa.Column("expiry_date", sa.Date(), nullable=True),
            sa.Column("strike_price", sa.Numeric(12, 2), nullable=True),
            sa.Column("option_type", sa.String(length=4), nullable=True),
            sa.Column("lot_size", sa.Integer(), server_default="1", nullable=False),
            sa.Column("lots", sa.Integer(), server_default="1", nullable=False),
            sa.Column("margin_blocked", sa.Numeric(14, 2), nullable=True),
            sa.Column("basket_id", uuid_type, nullable=True),
            sa.Column("strategy_name", sa.String(length=80), nullable=True),
        ):
            _ensure_column(inspector, "paper_trades", col)

        existing_idx = {idx["name"] for idx in inspector.get_indexes("paper_trades")}
        if "ix_paper_trades_underlying" not in existing_idx:
            op.create_index("ix_paper_trades_underlying", "paper_trades", ["underlying"])
        if "ix_paper_trades_basket_id" not in existing_idx:
            op.create_index("ix_paper_trades_basket_id", "paper_trades", ["basket_id"])

    inspector = sa.inspect(bind)
    for col in (
        sa.Column("skew_25d", sa.Float(), nullable=True),
        sa.Column("term_spread", sa.Float(), nullable=True),
    ):
        _ensure_column(inspector, "option_iv_history", col)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    _drop_column_if_exists(inspector, "option_iv_history", "term_spread")
    _drop_column_if_exists(inspector, "option_iv_history", "skew_25d")

    if "paper_trades" in inspector.get_table_names():
        existing_idx = {idx["name"] for idx in inspector.get_indexes("paper_trades")}
        for idx_name in ("ix_paper_trades_basket_id", "ix_paper_trades_underlying"):
            if idx_name in existing_idx:
                op.drop_index(idx_name, table_name="paper_trades")
        for col_name in (
            "strategy_name",
            "basket_id",
            "margin_blocked",
            "lots",
            "lot_size",
            "option_type",
            "strike_price",
            "expiry_date",
            "underlying",
            "instrument_type",
        ):
            _drop_column_if_exists(inspector, "paper_trades", col_name)
