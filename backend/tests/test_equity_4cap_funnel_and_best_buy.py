"""
Module 1 Automated Test Suite:
1. 4-Cap Market-Cap Segmentation & Routing (Large / Mid / Small / Micro Cap).
2. Strict No-Chasing / Pre-Trigger Best Buy Logic (CMP=400 -> Best Buy=415 (+12%+) vs rejected chased/low-payoff).
3. Macro Crash Stress Gate (COVID-2020 / Inflation regimes cleanly return 0 BUY picks + zero_stock_reason).
4. End-to-End ALL_INDIA_STRICT_PRETRIGGER Screener Filtering & Funnel Stage Telemetry.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.services.ai_engine import ai_engine_service, resolve_cap_segment
from backend.services.market_funnel import (
    assess_macro_stress_regime,
    classify_best_buy_eligibility,
)
from backend.services.screener import ScreenerService


def test_four_cap_resolution_and_ai_engine_routing():
    """Verify canonical 4-tier cap classifier and AI engine routing for all 4 cap tiers."""
    assert resolve_cap_segment("CUSTOM1.NS", 350_000_000_000.0) == "LARGE_CAP"  # ₹35,000 Cr
    assert resolve_cap_segment("CUSTOM2.NS", 120_000_000_000.0) == "MID_CAP"    # ₹12,000 Cr
    assert resolve_cap_segment("CUSTOM3.NS", 15_000_000_000.0) == "SMALL_CAP"   # ₹1,500 Cr
    assert resolve_cap_segment("CUSTOM4.NS", 2_500_000_000.0) == "MICRO_CAP"    # ₹250 Cr
    assert resolve_cap_segment("RELIANCE.NS", 0.0) == "LARGE_CAP"
    assert resolve_cap_segment("DIXON.NS", 0.0) == "MID_CAP"

    # Confirm all 4 cap keys can route cleanly inside _lgb_predict without error
    ind = {
        "rsi_14": 54.0,
        "macd": {"macd": 2.0, "signal": 1.2, "histogram": 0.8},
        "ema_9": 102.0,
        "ema_21": 100.0,
        "ema_50": 97.0,
        "ema_200": 92.0,
        "atr_14": 2.0,
        "adx_14": 24.0,
        "bb": {"upper": 106.0, "middle": 100.0, "lower": 94.0},
        "stoch_k": 55.0,
        "cci_20": 45.0,
        "close": 102.5,
        "volume": 200000,
        "vol_sma_20": 150000,
    }
    for cap in ("LARGE_CAP", "MID_CAP", "SMALL_CAP", "MICRO_CAP"):
        probs, _ = ai_engine_service._lgb_predict(ind, "TEST.NS", 2_000_000_000.0, compute_shap=False, segment=cap)
        assert probs is not None and len(probs) == 3


def test_strict_best_buy_pretrigger_vs_chased_rejection():
    """
    Validate exact user rule:
      - CMP=400, Best Buy=415 (Breakout Trigger), Target=465 (+12%+) -> ELIGIBLE (BREAKOUT_TRIGGER)
      - CMP=400, Best Buy=396, Target=408 -> REJECTED (chased + low residual payoff)
      - CMP=418, Best Buy=396 -> REJECTED (already ran past Best Buy)
      - CMP=392, Best Buy=396, Target=445 -> ELIGIBLE (ANTICIPATORY_DISCOUNT)
    """
    breakout_ok = classify_best_buy_eligibility(
        current_price=400.0,
        best_buy_price=415.0,
        target_price=466.0,   # +12.29% above 415
        stop_loss=394.0,      # risk=21 -> reward=51 (2.43 R:R)
        entry_type="BREAKOUT_CONFIRMATION",
        expected_value_pct=3.1,
    )
    assert breakout_ok.eligible is True
    assert breakout_ok.mode == "BREAKOUT_TRIGGER"
    assert breakout_ok.upside_from_best_buy_pct >= 12.0

    chased_low_gain = classify_best_buy_eligibility(
        current_price=400.0,
        best_buy_price=396.0,
        target_price=408.0,
        stop_loss=384.0,
        expected_value_pct=1.2,
    )
    assert chased_low_gain.eligible is False
    assert chased_low_gain.mode == "CHASED_ABOVE_BEST_BUY"

    already_ran = classify_best_buy_eligibility(
        current_price=418.0,
        best_buy_price=396.0,
        target_price=460.0,
        stop_loss=380.0,
        expected_value_pct=2.5,
    )
    assert already_ran.eligible is False
    assert already_ran.mode == "CHASED_ABOVE_BEST_BUY"

    discount_ok = classify_best_buy_eligibility(
        current_price=392.0,
        best_buy_price=396.0,
        target_price=445.0,   # +13.5% from CMP
        stop_loss=376.0,      # R:R = (445-396)/(396-376) = 2.45
        expected_value_pct=3.4,
    )
    assert discount_ok.eligible is True
    assert discount_ok.mode == "ANTICIPATORY_DISCOUNT"


def test_macro_crash_stress_gate_triggers_zero_stocks():
    """Verify COVID/Inflation crash parameters trip crash_lock_active cleanly."""
    crash = assess_macro_stress_regime(
        nifty_close=22500.0,
        nifty_ema20=23800.0,
        nifty_ema50=24200.0,
        vix_level=31.5,
        breadth_above_ema50_pct=16.0,
    )
    assert crash["regime"] == "SEVERE_CRASH"
    assert crash["crash_lock_active"] is True
    assert "Preserving capital" in (crash["zero_stock_reason"] or "")

    normal = assess_macro_stress_regime(
        nifty_close=25600.0,
        nifty_ema20=25200.0,
        nifty_ema50=24900.0,
        vix_level=14.5,
        breadth_above_ema50_pct=65.0,
    )
    assert normal["regime"] == "NORMAL"
    assert normal["crash_lock_active"] is False


@pytest.mark.asyncio
async def test_strict_pretrigger_screener_filters_chased_and_allows_zero_in_crash():
    """Verify ALL_INDIA_STRICT_PRETRIGGER hides chased picks and outputs 0 BUYs in macro crash."""
    fake_shortlist = [
        {"symbol": "BRK.NS", "delivery_pct": 55.0, "avg_turnover_cr": 20.0, "exchange": "NSE"},
        {"symbol": "DISC.NS", "delivery_pct": 60.0, "avg_turnover_cr": 20.0, "exchange": "NSE"},
        {"symbol": "CHASE.NS", "delivery_pct": 45.0, "avg_turnover_cr": 20.0, "exchange": "NSE"},
        {"symbol": "TINY.NS", "delivery_pct": 45.0, "avg_turnover_cr": 20.0, "exchange": "NSE"},
    ]
    mock_bars = {
        s["symbol"]: [
            {"timestamp": (datetime.now(timezone.utc) - timedelta(days=60 - i)).isoformat(), "open": 400.0, "high": 405.0, "low": 395.0, "close": 400.0, "volume": 100000}
            for i in range(60)
        ]
        for s in fake_shortlist
    }
    mock_quotes = {s["symbol"]: {"symbol": s["symbol"], "price": 400.0, "previous_close": 398.0} for s in fake_shortlist}

    async def _mock_analyze(sym, force_refresh=False, prefetched_quote=None, prefetched_nifty_indicators=None, prefetched_candles=None):
        if sym == "BRK.NS":
            bb, cmp_p, tgt, sl, et, ev = 415.0, 400.0, 466.0, 392.0, "BREAKOUT_CONFIRMATION", 3.4
        elif sym == "DISC.NS":
            bb, cmp_p, tgt, sl, et, ev = 396.0, 392.0, 445.0, 376.0, "PULLBACK_DIP_BUY", 3.6
        elif sym == "CHASE.NS":
            bb, cmp_p, tgt, sl, et, ev = 396.0, 412.0, 450.0, 380.0, "PULLBACK_DIP_BUY", 1.8
        else:
            bb, cmp_p, tgt, sl, et, ev = 396.0, 400.0, 408.0, 388.0, "PULLBACK_DIP_BUY", 0.9

        return {
            "symbol": sym,
            "name": sym,
            "cap_segment": "MID_CAP" if sym != "TINY.NS" else "MICRO_CAP",
            "action": "BUY",
            "total_score": 80.0,
            "is_below_best_buy": cmp_p <= bb,
            "high_profit_rank_score": 90.0 if sym == "BRK.NS" else 84.0,
            "indicators": {"ema_50": 380.0},
            "trade_plan": {
                "current_price": cmp_p,
                "best_buy_price": bb,
                "stop_loss": sl,
                "target_price": tgt,
                "expected_gain_pct": round((tgt - bb) / bb * 100.0, 2),
                "reward_to_risk": round((tgt - bb) / max(1.0, bb - sl), 2),
                "expected_value_pct": ev,
                "entry_type": et,
            },
        }

    with (
        patch("backend.services.screener.cache_get", new=AsyncMock(return_value=None)),
        patch("backend.services.screener.cache_set", new=AsyncMock(return_value=True)),
        patch("backend.data.ingestion.bhavcopy_service.bhavcopy_service.run_local_vectorized_funnel", new=AsyncMock(return_value=(fake_shortlist, mock_bars))),
        patch("backend.services.screener.market_data_service.fetch_quotes_bulk", new=AsyncMock(return_value=mock_quotes)),
        patch("backend.services.screener.market_data_service.fetch_candles", new=AsyncMock(return_value=mock_bars["BRK.NS"])),
        patch("backend.services.screener.indicator_service.compute_all", return_value={"close": 25500.0, "ema_21": 25100.0, "ema_50": 24800.0}),
        patch.object(ScreenerService, "_analyze_symbol", side_effect=_mock_analyze),
    ):
        # Need >=10 shortlist triggers bhavcopy funnel use; pass explicit symbols for deterministic check
        res = await ScreenerService.run_screener(
            symbols=[s["symbol"] for s in fake_shortlist],
            sector="ALL_INDIA_STRICT_PRETRIGGER",
            force_refresh=True,
        )
        syms = [b["symbol"] for b in res["buy_stocks"]]
        assert set(syms) == {"BRK.NS", "DISC.NS"}
        assert "CHASE.NS" not in syms
        assert "TINY.NS" not in syms
        assert res["summary"]["funnel_stages"]["raw_buy_signals"] == 4
        assert res["summary"]["funnel_stages"]["strict_pretrigger_final"] == 2
        assert res["summary"]["cap_breakdown"]["MID_CAP"] == 3
        assert res["summary"]["cap_breakdown"]["MICRO_CAP"] == 1

    # Now verify severe macro crash returns 0 BUY picks cleanly
    with (
        patch("backend.services.screener.cache_get", new=AsyncMock(return_value=None)),
        patch("backend.services.screener.cache_set", new=AsyncMock(return_value=True)),
        patch("backend.services.screener.market_data_service.fetch_quotes_bulk", new=AsyncMock(return_value=mock_quotes)),
        patch("backend.services.screener.market_data_service.fetch_candles", new=AsyncMock(return_value=mock_bars["BRK.NS"])),
        patch("backend.services.market_funnel.assess_macro_stress_regime", return_value={
            "regime": "SEVERE_CRASH",
            "crash_lock_active": True,
            "zero_stock_reason": "Crash test lock",
        }),
        patch.object(ScreenerService, "_analyze_symbol", side_effect=_mock_analyze),
    ):
        res_crash = await ScreenerService.run_screener(
            symbols=[s["symbol"] for s in fake_shortlist],
            sector="ALL_INDIA_STRICT_PRETRIGGER",
            force_refresh=True,
        )
        assert res_crash["buy_stocks"] == []
        assert res_crash["summary"]["crash_lock_active"] is True
        assert res_crash["summary"]["zero_stock_reason"] == "Crash test lock"
