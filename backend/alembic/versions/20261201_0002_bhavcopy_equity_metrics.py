"""Add Stock Bhavcopy metadata columns & fast candle funnel index.

Revision ID: 20261201_0002
Revises: 20261128_0001
Create Date: 2026-12-01 19:22:00+05:30
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "20261201_0002"
down_revision = "20261128_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "stocks" in inspector.get_table_names():
        existing_cols = {c["name"] for c in inspector.get_columns("stocks")}
        cols_to_add = [
            ("bse_scrip_code", sa.String(length=20)),
            ("series", sa.String(length=10)),
            ("last_close", sa.Float()),
            ("delivery_pct", sa.Float()),
            ("avg_turnover_cr", sa.Float()),
            ("last_bhavcopy_date", sa.String(length=10)),
        ]
        for col_name, col_type in cols_to_add:
            if col_name not in existing_cols:
                op.add_column("stocks", sa.Column(col_name, col_type, nullable=True))

        existing_indexes = {idx["name"] for idx in inspector.get_indexes("stocks")}
        for idx_name, cols in [
            ("ix_stocks_isin", ["isin"]),
            ("ix_stocks_bse_scrip_code", ["bse_scrip_code"]),
            ("ix_stocks_last_bhavcopy_date", ["last_bhavcopy_date"]),
        ]:
            if idx_name not in existing_indexes:
                op.create_index(idx_name, "stocks", cols, unique=False)

    if "candles" in inspector.get_table_names():
        candle_indexes = {idx["name"] for idx in inspector.get_indexes("candles")}
        if "ix_candles_tf_ts_symbol" not in candle_indexes:
            op.create_index(
                "ix_candles_tf_ts_symbol",
                "candles",
                ["timeframe", "timestamp", "symbol"],
                unique=False,
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "candles" in inspector.get_table_names():
        candle_indexes = {idx["name"] for idx in inspector.get_indexes("candles")}
        if "ix_candles_tf_ts_symbol" in candle_indexes:
            op.drop_index("ix_candles_tf_ts_symbol", table_name="candles")

    if "stocks" in inspector.get_table_names():
        existing_indexes = {idx["name"] for idx in inspector.get_indexes("stocks")}
        for idx_name in ("ix_stocks_last_bhavcopy_date", "ix_stocks_bse_scrip_code", "ix_stocks_isin"):
            if idx_name in existing_indexes:
                op.drop_index(idx_name, table_name="stocks")

        existing_cols = {c["name"] for c in inspector.get_columns("stocks")}
        for col_name in ("last_bhavcopy_date", "avg_turnover_cr", "delivery_pct", "last_close", "series", "bse_scrip_code"):
            if col_name in existing_cols:
                op.drop_column("stocks", col_name)
