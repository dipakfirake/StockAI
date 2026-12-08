"""Phase 1 schema foundations: daily delivery/FO/breadth/FII/events/lot tables & regime tagging.

Revision ID: 20261208_0004
Revises: 20261202_0003
Create Date: 2026-12-08 09:05:00+05:30
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "20261208_0004"
down_revision = "20261202_0003"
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
    tables = set(inspector.get_table_names())

    if "stock_delivery_daily" not in tables:
        op.create_table(
            "stock_delivery_daily",
            sa.Column("symbol", sa.String(length=30), nullable=False),
            sa.Column("trade_date", sa.Date(), nullable=False),
            sa.Column("close", sa.Float(), nullable=True),
            sa.Column("volume", sa.BigInteger(), nullable=True),
            sa.Column("delivery_qty", sa.BigInteger(), nullable=True),
            sa.Column("delivery_pct", sa.Float(), nullable=True),
            sa.Column("delivery_value_rs", sa.Float(), nullable=True),
            sa.Column("turnover_rs", sa.Float(), nullable=True),
            sa.Column("series", sa.String(length=10), nullable=True),
            sa.Column("is_t2t", sa.Boolean(), server_default=sa.text("false"), nullable=False),
            sa.Column("asm_gsm_stage", sa.String(length=20), nullable=True),
            sa.Column("bulk_net_qty", sa.BigInteger(), nullable=True),
            sa.Column("bulk_net_rs", sa.Float(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
            sa.PrimaryKeyConstraint("symbol", "trade_date", name="pk_stock_delivery_daily"),
        )
        op.create_index("ix_stock_delivery_daily_date_sym", "stock_delivery_daily", ["trade_date", "symbol"])

    if "futures_daily_bars" not in tables:
        op.create_table(
            "futures_daily_bars",
            sa.Column("underlying", sa.String(length=30), nullable=False),
            sa.Column("expiry_date", sa.Date(), nullable=False),
            sa.Column("trade_date", sa.Date(), nullable=False),
            sa.Column("instrument", sa.String(length=12), server_default="FUTSTK", nullable=False),
            sa.Column("expiry_rank", sa.Integer(), server_default="1", nullable=False),
            sa.Column("close", sa.Float(), nullable=False),
            sa.Column("settle_price", sa.Float(), nullable=True),
            sa.Column("oi", sa.BigInteger(), server_default="0", nullable=False),
            sa.Column("chg_oi", sa.BigInteger(), server_default="0", nullable=False),
            sa.Column("contracts", sa.BigInteger(), server_default="0", nullable=False),
            sa.Column("turnover_rs", sa.Float(), nullable=True),
            sa.Column("lot_size", sa.Integer(), nullable=True),
            sa.Column("mwpl", sa.BigInteger(), nullable=True),
            sa.Column("mwpl_used_pct", sa.Float(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
            sa.PrimaryKeyConstraint("underlying", "expiry_date", "trade_date", name="pk_futures_daily_bars"),
        )
        op.create_index("ix_futures_daily_bars_date_sym", "futures_daily_bars", ["trade_date", "underlying"])

    if "market_breadth_daily" not in tables:
        op.create_table(
            "market_breadth_daily",
            sa.Column("trade_date", sa.Date(), nullable=False),
            sa.Column("universe", sa.String(length=32), server_default="ALL_NSE", nullable=False),
            sa.Column("advances", sa.Integer(), server_default="0", nullable=False),
            sa.Column("declines", sa.Integer(), server_default="0", nullable=False),
            sa.Column("unchanged", sa.Integer(), server_default="0", nullable=False),
            sa.Column("ad_ratio", sa.Float(), server_default="1.0", nullable=False),
            sa.Column("ad_net", sa.Integer(), server_default="0", nullable=False),
            sa.Column("mcclellan_oscillator", sa.Float(), nullable=True),
            sa.Column("mcclellan_ema19", sa.Float(), nullable=True),
            sa.Column("mcclellan_ema39", sa.Float(), nullable=True),
            sa.Column("pct_above_20ema", sa.Float(), nullable=True),
            sa.Column("pct_above_50ema", sa.Float(), nullable=True),
            sa.Column("pct_above_200ema", sa.Float(), nullable=True),
            sa.Column("new_52w_highs", sa.Integer(), server_default="0", nullable=False),
            sa.Column("new_52w_lows", sa.Integer(), server_default="0", nullable=False),
            sa.Column("distribution_days_25d", sa.Integer(), server_default="0", nullable=False),
            sa.Column("midcap_nifty_ratio", sa.Float(), nullable=True),
            sa.Column("pairwise_corr_20d", sa.Float(), nullable=True),
            sa.Column("regime_state", sa.String(length=32), nullable=True),
            sa.Column("vix_close", sa.Float(), nullable=True),
            sa.Column("pcr_oi", sa.Float(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
            sa.PrimaryKeyConstraint("trade_date", "universe", name="pk_market_breadth_daily"),
        )

    if "fii_dii_daily" not in tables:
        op.create_table(
            "fii_dii_daily",
            sa.Column("trade_date", sa.Date(), nullable=False),
            sa.Column("fii_cash_buy", sa.Float(), nullable=True),
            sa.Column("fii_cash_sell", sa.Float(), nullable=True),
            sa.Column("fii_cash_net", sa.Float(), nullable=True),
            sa.Column("dii_cash_buy", sa.Float(), nullable=True),
            sa.Column("dii_cash_sell", sa.Float(), nullable=True),
            sa.Column("dii_cash_net", sa.Float(), nullable=True),
            sa.Column("fii_idx_fut_long", sa.Float(), nullable=True),
            sa.Column("fii_idx_fut_short", sa.Float(), nullable=True),
            sa.Column("fii_idx_fut_ls_ratio", sa.Float(), nullable=True),
            sa.Column("fii_net_3d_z", sa.Float(), nullable=True),
            sa.Column("fii_net_10d_z", sa.Float(), nullable=True),
            sa.Column("source", sa.String(length=40), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
            sa.PrimaryKeyConstraint("trade_date"),
        )

    if "corporate_events_calendar" not in tables:
        op.create_table(
            "corporate_events_calendar",
            sa.Column("symbol", sa.String(length=30), nullable=False),
            sa.Column("event_date", sa.Date(), nullable=False),
            sa.Column("event_type", sa.String(length=32), nullable=False),
            sa.Column("title", sa.String(length=255), nullable=False),
            sa.Column("impact", sa.String(length=20), server_default="MEDIUM", nullable=False),
            sa.Column("source", sa.String(length=40), nullable=True),
            sa.Column("is_earnings_blackout", sa.Boolean(), server_default=sa.text("false"), nullable=False),
            sa.Column("details_text", sa.Text(), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
            sa.PrimaryKeyConstraint("symbol", "event_date", "event_type", name="pk_corporate_events_cal"),
        )
        op.create_index("ix_corp_events_date_sym", "corporate_events_calendar", ["event_date", "symbol"])

    if "option_iv_history" not in tables:
        op.create_table(
            "option_iv_history",
            sa.Column("symbol", sa.String(length=30), nullable=False),
            sa.Column("trade_date", sa.Date(), nullable=False),
            sa.Column("atm_iv", sa.Float(), nullable=True),
            sa.Column("hv_20", sa.Float(), nullable=True),
            sa.Column("pcr_oi", sa.Float(), nullable=True),
            sa.Column("pcr_vol", sa.Float(), nullable=True),
            sa.Column("call_wall", sa.Float(), nullable=True),
            sa.Column("put_wall", sa.Float(), nullable=True),
            sa.Column("max_pain", sa.Float(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
            sa.PrimaryKeyConstraint("symbol", "trade_date", name="pk_option_iv_history"),
        )

    if "fno_lot_master" not in tables:
        op.create_table(
            "fno_lot_master",
            sa.Column("symbol", sa.String(length=30), nullable=False),
            sa.Column("underlying", sa.String(length=30), nullable=False),
            sa.Column("instrument_type", sa.String(length=16), server_default="FUTSTK", nullable=False),
            sa.Column("lot_size", sa.Integer(), nullable=False),
            sa.Column("step_size", sa.Float(), nullable=True),
            sa.Column("exchange", sa.String(length=10), server_default="NSE", nullable=False),
            sa.Column("effective_month", sa.String(length=16), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
            sa.PrimaryKeyConstraint("symbol"),
        )
        op.create_index("ix_fno_lot_master_underlying", "fno_lot_master", ["underlying"])

    inspector = sa.inspect(bind)
    for col in (
        sa.Column("delivery_qty", sa.BigInteger(), nullable=True),
        sa.Column("delivery_value_rs", sa.Float(), nullable=True),
        sa.Column("surveillance_stage", sa.String(length=20), nullable=True),
        sa.Column("is_t2t", sa.Boolean(), server_default=sa.text("false"), nullable=True),
        sa.Column("fno_lot_size", sa.Integer(), nullable=True),
        sa.Column("next_earnings_date", sa.String(length=10), nullable=True),
    ):
        _ensure_column(inspector, "stocks", col)

    _ensure_column(inspector, "swing_trade_audits", sa.Column("sector", sa.String(length=60), nullable=True))
    _ensure_column(inspector, "swing_trade_audits", sa.Column("macro_regime", sa.String(length=32), nullable=True))
    _ensure_column(inspector, "paper_trades", sa.Column("macro_regime", sa.String(length=32), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    _drop_column_if_exists(inspector, "paper_trades", "macro_regime")
    _drop_column_if_exists(inspector, "swing_trade_audits", "macro_regime")
    for col_name in ("next_earnings_date", "fno_lot_size", "is_t2t", "surveillance_stage", "delivery_value_rs", "delivery_qty"):
        _drop_column_if_exists(inspector, "stocks", col_name)

    tables = set(inspector.get_table_names())
    for tbl in (
        "fno_lot_master",
        "option_iv_history",
        "corporate_events_calendar",
        "fii_dii_daily",
        "market_breadth_daily",
        "futures_daily_bars",
        "stock_delivery_daily",
    ):
        if tbl in tables:
            op.drop_table(tbl)
