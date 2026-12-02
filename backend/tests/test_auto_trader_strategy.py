"""
Focused regression & integration tests for upgraded Auto-Trader & Two-Step Ratchet Engine:
1. Tight-R INTRADAY Two-Step SL Ratchet (-0.35R @ T1 -> BE+0.2% @ 1.5R -> +1.0R @ 2.0R -> T2/T3 runner),
   verifying the legacy hardcoded +1%/-1% premature stop-out bug is eliminated for both BUY and SELL.
2. Walk-Forward proven Auto-Trader entry gates: Macro Regime (^NSEI 20-EMA), Daily Trend, ADX >= 18,
   Relative Strength, 15m Session VWAP pullback, healthy RSI band, ATR-capped SL, and multi-tier T1/T2/T3.
3. IST trading windows (09:20-15:25 scan, 09:30-14:15 new entries, holiday/weekend blocks),
   daily 2-loss kill-switch, max concurrent position cap (4), and batched quote pre-filter (<= 8).
4. SMC_Engine uptrend RSI pullback confluence upgrade.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker

from backend.core.market_hours import IST_TZ
from backend.models.paper_trade import PaperTrade
from backend.models.settings import SystemSettings
from backend.models.user import User
from backend.services.institutional_hunter import SMC_Engine
from backend.services.paper_trading import PaperTradingService
from backend.tasks.auto_trader import (
    AI_TRADER_ID,
    MAX_CANDIDATES_PER_SCAN,
    MAX_DAILY_LOSSES,
    MAX_OPEN_POSITIONS,
    _select_proximal_candidates,
    count_daily_losses,
    count_open_positions,
    evaluate_intraday_setup,
    execute_smc_trade_if_confirmed,
    is_auto_trader_scan_window,
    is_entry_window_open,
)


@compiles(PG_UUID, "sqlite")
def _compile_pg_uuid_sqlite(type_, compiler, **kw):
    return "CHAR(36)"


class _AsyncSQLiteSessionProxy:
    """Thin AsyncSession wrapper over synchronous SQLite Session."""

    def __init__(self, sync_session: Session):
        self._s = sync_session

    def get_bind(self):
        return self._s.get_bind()

    def add(self, obj):
        return self._s.add(obj)

    def add_all(self, objs):
        return self._s.add_all(objs)

    async def execute(self, statement, params=None, **kwargs):
        return self._s.execute(statement, params or {}, **kwargs)

    async def commit(self):
        return self._s.commit()

    async def rollback(self):
        return self._s.rollback()

    async def flush(self):
        return self._s.flush()

    async def refresh(self, instance):
        return self._s.refresh(instance)


@contextmanager
def _sqlite_async_db():
    engine = create_engine("sqlite:///:memory:", future=True)
    for tbl in (User.__table__, SystemSettings.__table__, PaperTrade.__table__):
        tbl.create(engine, checkfirst=True)
    SessionLocal = sessionmaker(bind=engine, expire_on_commit=False, future=True)
    sync_s = SessionLocal()
    try:
        yield _AsyncSQLiteSessionProxy(sync_s)
    finally:
        sync_s.close()
        engine.dispose()


def _seed_ai_user(db: _AsyncSQLiteSessionProxy) -> User:
    ai_user = User(
        id=uuid.UUID(AI_TRADER_ID),
        email="ai-trader@stockai.local",
        name="AI Auto Trader",
        hashed_password="test-hash-not-used",
        is_admin=True,
        subscription_tier="PRO",
        is_active=True,
    )
    db.add(ai_user)
    db.add(SystemSettings(key="enable_coupled_sl_tp_ratchet", value="true", value_type="boolean"))
    return ai_user


def _make_15m_candles(close_now: float = 1004.0, bearish: bool = False) -> list[dict]:
    """Build synthetic same-day IST 15m session candles ending with a clean trigger candle."""
    candles = []
    base = 1000.0 if not bearish else 1010.0
    for idx in range(20):
        ts = f"2026-12-02T{4 + idx // 4:02d}:{(idx % 4) * 15:02d}:00+00:00"
        drift = (idx * 0.2) if not bearish else -(idx * 0.2)
        p = base + drift
        candles.append({
            "timestamp": ts,
            "open": p - 1.0,
            "high": p + 2.0,
            "low": p - 2.0,
            "close": p,
            "volume": 10000,
        })
    if not bearish:
        candles[-2] = {
            "timestamp": "2026-12-02T08:45:00+00:00",
            "open": close_now - 2.0,
            "high": close_now - 0.5,
            "low": close_now - 5.5,
            "close": close_now - 3.0,
            "volume": 11000,
        }
        candles[-1] = {
            "timestamp": "2026-12-02T09:00:00+00:00",
            "open": close_now - 2.5,
            "high": close_now + 0.5,
            "low": close_now - 5.0,
            "close": close_now,
            "volume": 18000,
        }
    else:
        candles[-2] = {
            "timestamp": "2026-12-02T08:45:00+00:00",
            "open": close_now + 1.5,
            "high": close_now + 5.0,
            "low": close_now + 0.5,
            "close": close_now + 3.0,
            "volume": 11000,
        }
        candles[-1] = {
            "timestamp": "2026-12-02T09:00:00+00:00",
            "open": close_now + 2.5,
            "high": close_now + 4.5,
            "low": close_now - 0.5,
            "close": close_now,
            "volume": 18000,
        }
    return candles


@pytest.mark.asyncio
async def test_intraday_two_step_ratchet_prevents_premature_1pct_stopout():
    """Verify tight-R INTRADAY BUY cuts risk to -0.35R at T1 instead of jumping SL to Entry*1.01 > price."""
    with _sqlite_async_db() as db:
        _seed_ai_user(db)
        await db.commit()

        quote_state = {"price": 1000.0}

        async def mock_fetch_quote(sym):
            return {"symbol": sym, "price": quote_state["price"]}

        async def mock_fetch_bulk(syms, use_fallback=True):
            return {s: {"symbol": s, "price": quote_state["price"]} for s in syms}

        with patch("backend.services.paper_trading.is_indian_market_open", return_value=True), \
             patch("backend.services.paper_trading.market_data_service.fetch_quote", side_effect=mock_fetch_quote), \
             patch("backend.services.paper_trading.market_data_service.fetch_quotes_bulk", side_effect=mock_fetch_bulk), \
             patch("backend.services.market_depth_service.market_depth_service.get_market_depth", new=AsyncMock(return_value=None)), \
             patch("backend.api.websocket.broadcast_alert", new_callable=AsyncMock):

            trade = await PaperTradingService.place_order(
                db=db,
                user_id=AI_TRADER_ID,
                symbol="TCS.NS",
                direction="BUY",
                quantity=100,
                order_type="MARKET",
                product_type="INTRADAY",
                target_price=1013.2,
                stop_loss=994.0,     # Risk = 6.0 (0.6%)
                target_1=1006.0,     # +1.0R (< Entry * 1.01 = 1010.0)
                target_2=1013.2,     # +2.2R
                target_3=1016.8,     # +2.8R
                trailing_enabled=True,
            )
            await db.commit()
            assert float(trade.stop_loss) == 994.0
            actual_entry = float(trade.entry_price)
            expected_risk_cut = actual_entry - 0.35 * (actual_entry - 994.0)
            expected_be_lock = actual_entry * 1.002

            # Tick 1 (+1.0R hit at 1006.2): MUST remain OPEN and step SL to -0.35R
            quote_state["price"] = 1006.2
            await PaperTradingService.evaluate_open_trades(db)
            await db.commit()
            await db.refresh(trade)
            assert trade.status == "OPEN"
            assert trade.ratchet_stage == "RISK_REDUCED"
            assert float(trade.stop_loss) == pytest.approx(expected_risk_cut, abs=0.05)

            # Tick 2 (+1.5R / half_t2 hit at 1009.8): BE + 0.2% lock
            quote_state["price"] = 1009.8
            await PaperTradingService.evaluate_open_trades(db)
            await db.commit()
            await db.refresh(trade)
            assert trade.status == "OPEN"
            assert trade.ratchet_stage == "BREAKEVEN_LOCKED"
            assert float(trade.stop_loss) == pytest.approx(expected_be_lock, abs=0.05)

            # Tick 3 (+2.0R hit at 1012.8): lock T1 = 1006.0
            quote_state["price"] = 1012.8
            await PaperTradingService.evaluate_open_trades(db)
            await db.commit()
            await db.refresh(trade)
            assert trade.status == "OPEN"
            assert trade.ratchet_stage == "T2_RATCHET_ACTIVE"
            assert float(trade.stop_loss) >= 1006.0

            # Tick 4 (T2 crossed at 1013.6): T3 trailing active, still OPEN
            quote_state["price"] = 1013.6
            await PaperTradingService.evaluate_open_trades(db)
            await db.commit()
            await db.refresh(trade)
            assert trade.status == "OPEN"
            assert trade.ratchet_stage == "T3_RATCHET_ACTIVE"

            # Tick 5 (T3 hit at 1017.0): exits with full runner profit
            quote_state["price"] = 1017.0
            await PaperTradingService.evaluate_open_trades(db)
            await db.commit()
            await db.refresh(trade)
            assert trade.status == "CLOSED"
            assert trade.ratchet_stage == "TARGET_3_ACHIEVED"
            assert float(trade.realized_pnl) > 1200.0


@pytest.mark.asyncio
async def test_intraday_two_step_ratchet_risk_reduction_limits_loss_and_sell_symmetry():
    """Verify pullback after T1 stops out at -0.35R (65% smaller risk) AND verify SELL symmetry."""
    with _sqlite_async_db() as db:
        _seed_ai_user(db)
        await db.commit()

        prices = {"TCS.NS": 1000.0, "INFY.NS": 1000.0}

        async def mock_fetch_quote(sym):
            return {"symbol": sym, "price": prices[sym]}

        async def mock_fetch_bulk(syms, use_fallback=True):
            return {s: {"symbol": s, "price": prices.get(s, 1000.0)} for s in syms}

        with patch("backend.services.paper_trading.is_indian_market_open", return_value=True), \
             patch("backend.services.paper_trading.market_data_service.fetch_quote", side_effect=mock_fetch_quote), \
             patch("backend.services.paper_trading.market_data_service.fetch_quotes_bulk", side_effect=mock_fetch_bulk), \
             patch("backend.services.market_depth_service.market_depth_service.get_market_depth", new=AsyncMock(return_value=None)), \
             patch("backend.api.websocket.broadcast_alert", new_callable=AsyncMock):

            buy_trade = await PaperTradingService.place_order(
                db=db,
                user_id=AI_TRADER_ID,
                symbol="TCS.NS",
                direction="BUY",
                quantity=100,
                product_type="INTRADAY",
                target_price=1013.2,
                stop_loss=994.0,
                target_1=1006.0,
                target_2=1013.2,
                target_3=1016.8,
                trailing_enabled=True,
            )
            sell_trade = await PaperTradingService.place_order(
                db=db,
                user_id=AI_TRADER_ID,
                symbol="INFY.NS",
                direction="SELL",
                quantity=100,
                product_type="INTRADAY",
                target_price=986.8,
                stop_loss=1006.0,
                target_1=994.0,
                target_2=986.8,
                target_3=983.2,
                trailing_enabled=True,
            )
            await db.commit()

            # Move both +1.0R -> both cut initial risk by 65%
            prices["TCS.NS"] = 1006.1
            prices["INFY.NS"] = 993.9
            await PaperTradingService.evaluate_open_trades(db)
            await db.commit()
            await db.refresh(buy_trade)
            await db.refresh(sell_trade)
            assert buy_trade.ratchet_stage == "RISK_REDUCED"
            assert sell_trade.ratchet_stage == "RISK_REDUCED"
            sell_entry = float(sell_trade.entry_price)
            expected_sell_cut = sell_entry + 0.35 * (1006.0 - sell_entry)
            assert float(sell_trade.stop_loss) == pytest.approx(expected_sell_cut, abs=0.05)

            # TCS pulls back to 997.8 -> closed at -0.35R risk cut (~-450 vs ~-840 unreduced SL)
            prices["TCS.NS"] = 997.8
            # INFY pushes down to T3 (983.0) -> closed at full T3 runner profit
            prices["INFY.NS"] = 983.0
            await PaperTradingService.evaluate_open_trades(db)
            await db.commit()
            await db.refresh(buy_trade)
            await db.refresh(sell_trade)

            assert buy_trade.status == "CLOSED"
            assert buy_trade.ratchet_stage == "STOPLOSS_HIT"
            assert float(buy_trade.realized_pnl) > -500.0

            assert sell_trade.status == "CLOSED"
            assert sell_trade.ratchet_stage == "TARGET_3_ACHIEVED"
            assert float(sell_trade.realized_pnl) > 1200.0


def test_auto_trader_setup_respects_regime_adx_rs_vwap_and_rsi_gates():
    """Verify evaluate_intraday_setup enforces macro regime, ADX, RS, VWAP location, and RSI bounds."""
    candles_buy = _make_15m_candles(1004.0, bearish=False)
    ind_ok = {
        "rsi_14": 54.0,
        "ema_9": 1002.5,
        "ema_21": 1001.0,
        "atr_14": 4.0,
        "vol_sma_20": 12000.0,
        "vwap": 1002.0,
    }
    smc_bull = {
        "daily_context": {
            "above_ema21": True,
            "above_ema50": True,
            "above_ema200": True,
            "adx_14": 24.0,
            "rs_excess": 0.03,
        },
        "fvgs": [],
    }

    # Valid bull regime + uptrend + VWAP pullback -> BUY with 1.0R / 2.2R / 2.8R targets
    setup = evaluate_intraday_setup(
        candles_15m=candles_buy,
        indicators_15m=ind_ok,
        smc_data=smc_bull,
        market_regime={"bull20": True, "deep_bear": False},
    )
    assert setup is not None
    assert setup["action"] == "BUY"
    assert setup["stop_loss"] < setup["entry_price"] < setup["target_1"] < setup["target_2"] < setup["target_3"]

    # Bear Nifty (^NSEI < 20-EMA) must veto BUY
    assert evaluate_intraday_setup(
        candles_15m=candles_buy,
        indicators_15m=ind_ok,
        smc_data=smc_bull,
        market_regime={"bull20": False, "deep_bear": False},
    ) is None

    # Low ADX chop (< 18) must veto entry
    smc_chop = {**smc_bull, "daily_context": {**smc_bull["daily_context"], "adx_14": 14.5}}
    assert evaluate_intraday_setup(
        candles_15m=candles_buy,
        indicators_15m=ind_ok,
        smc_data=smc_chop,
        market_regime={"bull20": True, "deep_bear": False},
    ) is None

    # Weak relative strength (-4% vs Nifty) must veto BUY
    smc_weak_rs = {**smc_bull, "daily_context": {**smc_bull["daily_context"], "rs_excess": -0.04}}
    assert evaluate_intraday_setup(
        candles_15m=candles_buy,
        indicators_15m=ind_ok,
        smc_data=smc_weak_rs,
        market_regime={"bull20": True, "deep_bear": False},
    ) is None

    # Overbought RSI (> 66) must veto BUY
    assert evaluate_intraday_setup(
        candles_15m=candles_buy,
        indicators_15m={**ind_ok, "rsi_14": 72.0},
        smc_data=smc_bull,
        market_regime={"bull20": True, "deep_bear": False},
    ) is None

    # Deep-Bear short requires regime_deep_bear=True and weak stock RS
    candles_sell = _make_15m_candles(1004.0, bearish=True)
    ind_sell = {**ind_ok, "ema_9": 1005.0, "ema_21": 1006.5, "vwap": 1005.0, "rsi_14": 46.0}
    smc_bear = {
        "daily_context": {
            "above_ema21": False,
            "above_ema50": False,
            "above_ema200": False,
            "adx_14": 25.0,
            "rs_excess": -0.03,
        },
        "fvgs": [],
    }
    assert evaluate_intraday_setup(
        candles_15m=candles_sell,
        indicators_15m=ind_sell,
        smc_data=smc_bear,
        market_regime={"bull20": False, "deep_bear": False},
    ) is None
    sell_setup = evaluate_intraday_setup(
        candles_15m=candles_sell,
        indicators_15m=ind_sell,
        smc_data=smc_bear,
        market_regime={"bull20": False, "deep_bear": True},
    )
    assert sell_setup is not None and sell_setup["action"] == "SELL"
    assert sell_setup["stop_loss"] > sell_setup["entry_price"] > sell_setup["target_1"] > sell_setup["target_2"] > sell_setup["target_3"]


def test_ist_market_windows_and_bulk_candidate_prefilter():
    """Verify IST windows (09:20-15:25 scan, 09:30-14:15 entries, holiday blocks) and bulk cap <= 8."""
    # Wednesday trading day (02 Dec 2026)
    assert is_auto_trader_scan_window(datetime(2026, 12, 2, 9, 25, tzinfo=IST_TZ)) is True
    assert is_entry_window_open(datetime(2026, 12, 2, 9, 25, tzinfo=IST_TZ)) is False   # Before 09:30 open filter
    assert is_entry_window_open(datetime(2026, 12, 2, 10, 45, tzinfo=IST_TZ)) is True
    assert is_entry_window_open(datetime(2026, 12, 2, 14, 20, tzinfo=IST_TZ)) is False  # After 14:15 cutoff
    assert is_auto_trader_scan_window(datetime(2026, 12, 2, 15, 30, tzinfo=IST_TZ)) is False
    # Sunday & Republic Day holiday
    assert is_auto_trader_scan_window(datetime(2026, 12, 6, 11, 0, tzinfo=IST_TZ)) is False
    assert is_entry_window_open(datetime(2026, 1, 26, 11, 0, tzinfo=IST_TZ)) is False

    universe = {
        f"SYM{i}.NS": {
            "last_price": 100.0,
            "daily_context": {
                "last_price": 100.0,
                "above_ema21": True,
                "above_ema50": True,
                "above_ema200": True,
                "adx_14": 22.0,
                "rs_excess": 0.02,
            },
            "fvgs": [],
        }
        for i in range(25)
    }
    quotes = {f"SYM{i}.NS": {"price": 100.2} for i in range(25)}
    picked = _select_proximal_candidates(universe, quotes, {"bull20": True, "deep_bear": False})
    assert len(picked) == MAX_CANDIDATES_PER_SCAN


@pytest.mark.asyncio
async def test_auto_trader_executes_with_targets_and_enforces_daily_loss_breaker():
    """Verify multi-tier T1/T2/T3 order placement and MAX_DAILY_LOSSES=2 circuit breaker."""
    now_ist = datetime(2026, 12, 2, 11, 0, tzinfo=IST_TZ)
    candles_buy = _make_15m_candles(1004.0, bearish=False)
    smc_payload = {
        "fvgs": [],
        "daily_context": {
            "above_ema21": True,
            "above_ema50": True,
            "above_ema200": True,
            "adx_14": 23.0,
            "rs_excess": 0.02,
        },
    }
    ind_ok = {
        "rsi_14": 53.0,
        "ema_9": 1002.5,
        "ema_21": 1001.0,
        "atr_14": 4.0,
        "vol_sma_20": 12000.0,
        "vwap": 1002.0,
    }

    with _sqlite_async_db() as db:
        _seed_ai_user(db)
        await db.commit()

        with patch("backend.services.paper_trading.is_indian_market_open", return_value=True), \
             patch("backend.services.paper_trading.market_data_service.fetch_quote", new_callable=AsyncMock, return_value={"symbol": "ICICIBANK.NS", "price": 1004.0}), \
             patch("backend.services.market_depth_service.market_depth_service.get_market_depth", new=AsyncMock(return_value=None)), \
             patch("backend.tasks.auto_trader.market_data_service.fetch_candles", new_callable=AsyncMock, return_value=candles_buy), \
             patch("backend.tasks.auto_trader.indicator_service.compute_all", return_value=ind_ok):

            trade = await execute_smc_trade_if_confirmed(
                db=db,
                symbol="ICICIBANK.NS",
                smc_data=smc_payload,
                is_enabled=True,
                now_ist=now_ist,
                enforce_entry_window=True,
                market_regime={"bull20": True, "deep_bear": False},
            )
            await db.commit()
            assert trade is not None
            assert float(trade.target_1) > float(trade.entry_price)
            assert float(trade.target_2) > float(trade.target_1)
            assert float(trade.target_3) > float(trade.target_2)
            assert trade.trailing_enabled is True
            assert await count_open_positions(db) == 1

            # Seed 2 realized closed losses today (IST) -> circuit breaker must block M&M.NS
            for idx, sym in enumerate(("HDFCBANK.NS", "SBIN.NS")):
                db.add(
                    PaperTrade(
                        user_id=uuid.UUID(AI_TRADER_ID),
                        symbol=sym,
                        direction="BUY",
                        product_type="INTRADAY",
                        quantity=10,
                        entry_price=Decimal("1000.0"),
                        exit_price=Decimal("995.0"),
                        realized_pnl=Decimal("-60.0"),
                        status="CLOSED",
                        opened_at=now_ist.astimezone(timezone.utc),
                        closed_at=now_ist.astimezone(timezone.utc),
                    )
                )
            await db.commit()
            assert await count_daily_losses(db, now_ist=now_ist) >= MAX_DAILY_LOSSES

            blocked = await execute_smc_trade_if_confirmed(
                db=db,
                symbol="M&M.NS",
                smc_data=smc_payload,
                is_enabled=True,
                now_ist=now_ist,
                enforce_entry_window=True,
                market_regime={"bull20": True, "deep_bear": False},
            )
            assert blocked is None


def test_smc_engine_confluence_rewards_healthy_uptrend_pullback():
    """Verify SMC_Engine._compute_confluence scores healthy uptrend pullbacks (RSI 40-62) high."""
    engine = SMC_Engine()
    candles = [{"open": 100.0, "high": 102.0, "low": 99.0, "close": 101.0, "volume": 10000} for _ in range(25)]
    candles[-1]["volume"] = 18000
    fvg = {"type": "bullish_fvg", "top": 102.0, "bottom": 100.0, "gap_pct": 1.2}
    ind = {"rsi_14": 52.0, "ema_21": 100.5, "ema_50": 97.0, "adx_14": 24.0}
    res = engine._compute_confluence(candles, fvg, indicators=ind)
    assert res["score"] >= 80
    assert res["grade"] in ("A", "A+")
