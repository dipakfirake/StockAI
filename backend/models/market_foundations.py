"""
Phase 1 Daily Exchange, F&O, Macro Breadth & Calendar Models (`U-029`..`U-050`, `U-054`, `U-069`, `U-143`, `U-173`).

All models use SQLite + PostgreSQL compatible column types (`Float`, `BigInteger`, `Integer`,
`Date`, `DateTime(timezone=True)`, `Boolean`, `String`, `Text`) so automated SQLite tests and
production Neon / TimescaleDB migrations behave identically without locking the `candles` hypertable.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Float,
    Index,
    Integer,
    PrimaryKeyConstraint,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column

from backend.core.database import Base


class StockDeliveryDaily(Base):
    """Daily NSE/BSE delivery volume (`DELIV_QTY`, `DELIV_PER`), surveillance & bulk-deal print ledger."""

    __tablename__ = "stock_delivery_daily"
    __table_args__ = (
        PrimaryKeyConstraint("symbol", "trade_date", name="pk_stock_delivery_daily"),
        Index("ix_stock_delivery_daily_date_sym", "trade_date", "symbol"),
    )

    symbol: Mapped[str] = mapped_column(String(30), nullable=False)
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    close: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    volume: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    delivery_qty: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    delivery_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    delivery_value_rs: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    turnover_rs: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    series: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    is_t2t: Mapped[bool] = mapped_column(Boolean, default=False)
    asm_gsm_stage: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    bulk_net_qty: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    bulk_net_rs: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )


class FuturesDailyBar(Base):
    """Daily Near / Next / Far Futures contract settlement & OI bar ingested from NSE FO UDiFF Bhavcopy."""

    __tablename__ = "futures_daily_bars"
    __table_args__ = (
        PrimaryKeyConstraint("underlying", "expiry_date", "trade_date", name="pk_futures_daily_bars"),
        Index("ix_futures_daily_bars_date_sym", "trade_date", "underlying"),
    )

    underlying: Mapped[str] = mapped_column(String(30), nullable=False)
    expiry_date: Mapped[date] = mapped_column(Date, nullable=False)
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    instrument: Mapped[str] = mapped_column(String(12), nullable=False, default="FUTSTK")
    expiry_rank: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    close: Mapped[float] = mapped_column(Float, nullable=False)
    settle_price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    oi: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    chg_oi: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    contracts: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    turnover_rs: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    lot_size: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    mwpl: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    mwpl_used_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )


class MarketBreadthDaily(Base):
    """Daily full-universe A/D line, McClellan Oscillator, EMA ladder, 52W highs/lows & regime state."""

    __tablename__ = "market_breadth_daily"
    __table_args__ = (
        PrimaryKeyConstraint("trade_date", "universe", name="pk_market_breadth_daily"),
    )

    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    universe: Mapped[str] = mapped_column(String(32), nullable=False, default="ALL_NSE")
    advances: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    declines: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    unchanged: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    ad_ratio: Mapped[float] = mapped_column(Float, nullable=False, default=1.0)
    ad_net: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    mcclellan_oscillator: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    mcclellan_ema19: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    mcclellan_ema39: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    pct_above_20ema: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    pct_above_50ema: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    pct_above_200ema: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    new_52w_highs: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    new_52w_lows: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    distribution_days_25d: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    midcap_nifty_ratio: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    pairwise_corr_20d: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    regime_state: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    vix_close: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    pcr_oi: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )


class FiiDiiDaily(Base):
    """Historical NSE FII/DII cash & index futures participant positioning for 3D/10D Z-scores."""

    __tablename__ = "fii_dii_daily"

    trade_date: Mapped[date] = mapped_column(Date, primary_key=True)
    fii_cash_buy: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    fii_cash_sell: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    fii_cash_net: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    dii_cash_buy: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    dii_cash_sell: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    dii_cash_net: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    fii_idx_fut_long: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    fii_idx_fut_short: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    fii_idx_fut_ls_ratio: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    fii_net_3d_z: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    fii_net_10d_z: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    source: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )


class CorporateEventRecord(Base):
    """Dynamic earnings, RBI/CPI macro, rebalance, and corporate action calendar persisted in DB."""

    __tablename__ = "corporate_events_calendar"
    __table_args__ = (
        PrimaryKeyConstraint("symbol", "event_date", "event_type", name="pk_corporate_events_cal"),
        Index("ix_corp_events_date_sym", "event_date", "symbol"),
    )

    symbol: Mapped[str] = mapped_column(String(30), nullable=False)
    event_date: Mapped[date] = mapped_column(Date, nullable=False)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)  # EARNINGS, BONUS, SPLIT, MACRO, EXPIRY, REBALANCE
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    impact: Mapped[str] = mapped_column(String(20), nullable=False, default="MEDIUM")
    source: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    is_earnings_blackout: Mapped[bool] = mapped_column(Boolean, default=False)
    details_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc)
    )


class OptionIvHistory(Base):
    """Daily ATM IV, HV20, PCR, and OI walls ledger for real 252D IVR / IVP tracking."""

    __tablename__ = "option_iv_history"
    __table_args__ = (
        PrimaryKeyConstraint("symbol", "trade_date", name="pk_option_iv_history"),
    )

    symbol: Mapped[str] = mapped_column(String(30), nullable=False)
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    atm_iv: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    hv_20: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    pcr_oi: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    pcr_vol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    call_wall: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    put_wall: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    max_pain: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    skew_25d: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    term_spread: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )


class FnoLotMaster(Base):
    """Canonical exchange-synced F&O lot size and strike-step registry."""

    __tablename__ = "fno_lot_master"

    symbol: Mapped[str] = mapped_column(String(30), primary_key=True)
    underlying: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    instrument_type: Mapped[str] = mapped_column(String(16), nullable=False, default="FUTSTK")
    lot_size: Mapped[int] = mapped_column(Integer, nullable=False)
    step_size: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    exchange: Mapped[str] = mapped_column(String(10), nullable=False, default="NSE")
    effective_month: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc)
    )
