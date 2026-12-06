"""
Regression tests for:
1. Single-chunk Fyers 1D rolling history fetch (limit=250 -> <=365d -> 1 request instead of 2).
2. Restructured NSE tickers (TMPV.NS, TMCV.NS, LTM.NS replacing dead 404 TATAMOTORS.NS / LTIM.NS).
3. Celery task routing for ALL_INDIA_STRICT_PRETRIGGER (`symbols=None` 10-stage funnel).
4. Bull-market positive compounder protection against false DEFENSIVE -10 penalty & 0.992 50-EMA tolerance.
5. Futures active_model metadata consistency.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.services.futures_engine import STOCK_FUTURES_UNIVERSE, futures_engine
from backend.services.market_data import MarketDataService
from backend.services.ml.intraday_engine import intraday_engine
from backend.services.options_intelligence import OPTION_ELIGIBLE_UNIVERSE
from backend.services.screener import SECTOR_UNIVERSES, screener_service
from backend.tasks import market_tasks


def _make_daily_bars(days: int = 120, base: float = 1000.0, slope: float = 1.5) -> list[dict]:
    now = datetime.now(timezone.utc)
    out = []
    for i in range(days):
        px = base + i * slope
        out.append({
            "timestamp": (now - timedelta(days=days - i)).isoformat(),
            "open": round(px - 2.0, 2),
            "high": round(px + 6.0, 2),
            "low": round(px - 5.0, 2),
            "close": round(px, 2),
            "volume": 2_000_000,
        })
    return out


@pytest.mark.asyncio
async def test_fetch_candles_limit_250_uses_single_fyers_chunk():
    """Rolling 1D limit=250 scans must fit inside 1 Fyers <=365d request so 25-stock Nifty scans stay under 40 req/min."""
    MarketDataService.reset_fyers_health()
    MarketDataService._fyers_request_timestamps.clear()

    today_ts = int(datetime.now(timezone.utc).timestamp())
    mock_fyers = MagicMock()
    mock_fyers.history.return_value = {
        "s": "ok",
        "candles": [[today_ts - (240 - i) * 86400, 100 + i, 102 + i, 99 + i, 101 + i, 100000] for i in range(240)],
    }

    with patch("backend.services.market_data.cache_get", new_callable=AsyncMock, return_value=None), \
         patch("backend.services.market_data.cache_set", new_callable=AsyncMock), \
         patch.object(MarketDataService, "check_credentials_changed", new_callable=AsyncMock, return_value=False), \
         patch.object(MarketDataService, "acquire_fyers_rate_budget_slot", new_callable=AsyncMock, return_value=True), \
         patch.object(MarketDataService, "_get_fyers_client", new_callable=AsyncMock, return_value=mock_fyers):
        bars = await MarketDataService.fetch_candles("RELIANCE.NS", "1d", limit=250)

    assert len(bars) == 240
    assert mock_fyers.history.call_count == 1


def test_universes_use_active_nse_tickers():
    """Screener and F&O universes must use active post-restructure tickers TMPV.NS & LTM.NS cleanly."""
    assert len(SECTOR_UNIVERSES["NIFTY_50"]) == 25
    assert "TATAMOTORS.NS" not in SECTOR_UNIVERSES["NIFTY_50"]
    assert "TMPV.NS" in SECTOR_UNIVERSES["NIFTY_50"]
    assert "LTIM.NS" not in SECTOR_UNIVERSES["IT"]
    assert "LTM.NS" in SECTOR_UNIVERSES["IT"]
    assert "TMPV.NS" in SECTOR_UNIVERSES["AUTO"] and "TMCV.NS" in SECTOR_UNIVERSES["AUTO"]
    assert "TMPV.NS" in STOCK_FUTURES_UNIVERSE
    assert "TMPV.NS" in OPTION_ELIGIBLE_UNIVERSE


@pytest.mark.asyncio
async def test_celery_strict_pretrigger_runs_full_market_funnel():
    """Celery task for ALL_INDIA_STRICT_PRETRIGGER must pass symbols=None so the 10-stage Bhavcopy funnel runs."""
    with patch("backend.core.cache.cache_get", new_callable=AsyncMock, return_value=None), \
         patch("backend.services.screener.ScreenerService._claim_scan_job", new_callable=AsyncMock, return_value=True), \
         patch("backend.services.screener.ScreenerService._execute_claimed_scan_job", new_callable=AsyncMock, return_value={"ok": True}) as mock_exec:
        await market_tasks._run_sector_screener_async(
            sector="ALL_INDIA_STRICT_PRETRIGGER",
            force_refresh=True,
            job_id="job_strict_1",
        )
    assert mock_exec.call_count == 1
    assert mock_exec.call_args.kwargs["symbols"] is None


@pytest.mark.asyncio
async def test_bull_market_positive_compounder_not_hit_with_defensive_penalty():
    """A rising stock (+4% 20D) during a +9.5% Nifty bull rally must not receive false -10 DEFENSIVE demotion."""
    bars = _make_daily_bars(days=120, base=2000.0, slope=1.0)
    nifty_ind = {"close": 25670.0, "ema_20": 25138.0, "ema_21": 25138.0, "ema_50": 24391.0, "rsi_14": 62.0, "price_return_20d": 0.095}
    mock_committee = {
        "hygiene": MagicMock(is_valid=True, is_tradable=True, veto_reason=None, metrics={}),
        "regime_label": "LAGGING_ALPHA",
        "is_nifty_bearish": False,
        "poc": 2110.0,
        "avwap_20": 2108.0,
        "confluence_best_buy": 2112.0,
        "entry_timing_status": "PRE_BUY_APPROACHING",
        "best_buy_reach_prob": 0.85,
        "t2_hit_prob_at_best_buy": 0.58,
        "calibrated_win_prob": 0.61,
        "model_disagreement": 0.04,
        "is_high_uncertainty": False,
        "delivery_adjustment": 0.0,
        "institutional_score": 73.0,
        "sl_atr_mult": 1.25,
        "t1_ratchet_fraction": 0.55,
        "min_ev_pct_buy": 1.5,
        "cost_pct": 0.20,
        "agent_opinions": [],
        "professional_advisory": None,
    }

    with patch("backend.services.screener.cache_get", new_callable=AsyncMock, return_value=None), \
         patch("backend.services.screener.cache_set", new_callable=AsyncMock), \
         patch("backend.services.screener.market_data_service.get_stock_info", new_callable=AsyncMock, return_value={"roe": 0.18, "pe_ratio": 22.0, "debt_to_equity": 0.3, "revenue_growth": 0.16}), \
         patch("backend.services.screener.market_data_service.fetch_corporate_events", new_callable=AsyncMock, return_value={}), \
         patch("backend.data.ingestion.news_scraper.fetch_stock_news", new_callable=AsyncMock, return_value=[]), \
         patch("backend.services.corporate_actions_service.corporate_actions_service.fetch_live_corporate_actions", new_callable=AsyncMock, return_value={"splits": []}), \
         patch("backend.services.screener.indicator_service.compute_all", return_value={
             "close": 2120.0, "ema_9": 2118.0, "ema_21": 2112.0, "ema_50": 2121.0, "ema_200": 1980.0,
             "atr_14": 48.0, "rsi_14": 58.0, "adx_14": 24.0, "price_return_20d": 0.04,
             "rs_momentum_20d": -0.055, "bb": {"middle": 2105.0, "upper": 2250.0, "lower": 1970.0},
         }), \
         patch("backend.services.screener.signal_engine.evaluate", return_value=[{"composite_rating": 82.0}]), \
         patch("backend.services.screener.ai_engine_service.score", return_value={"probabilities": {"buy": 0.62, "sell": 0.14}, "confidence": 0.66}), \
         patch("backend.services.agents.quant_committee.QuantCommittee.evaluate", return_value=mock_committee):
        res = await screener_service._analyze_symbol(
            "BHARTIARTL.NS",
            force_refresh=True,
            prefetched_candles=bars,
            prefetched_quote={"price": 2120.0, "change_pct": 0.4},
            prefetched_nifty_indicators=nifty_ind,
        )

    assert res["market_defense_active"] is False
    assert res["total_score"] >= 70.0
    # 2120 vs 50-EMA 2121 is within 0.8% tolerance (0.992), so not vetoed on hairline 1 rupee
    assert res["action"] == "BUY"


def test_futures_and_intraday_engines_expose_active_model():
    bars = _make_daily_bars(days=80, base=1300.0, slope=2.0)
    res = futures_engine.analyze_futures_contract(symbol="RELIANCE.NS", candles=bars, spot_price=1458.0, days_to_expiry=20)
    assert res is not None
    assert "active_model" in res
    assert res["active_model"] == res["model_used"]

    # 15m intraday active_model schema parity
    now = datetime.now(timezone.utc)
    bars15 = [
        {
            "timestamp": (now - timedelta(minutes=15 * (60 - i))).isoformat(),
            "open": 1000.0 + i * 0.5,
            "high": 1002.0 + i * 0.5,
            "low": 999.0 + i * 0.5,
            "close": 1001.0 + i * 0.5,
            "volume": 50_000,
        }
        for i in range(60)
    ]
    intra = intraday_engine.analyze_intraday_symbol("RELIANCE.NS", bars15)
    assert intra is not None
    assert "active_model" in intra
    assert intra["active_model"] == intra["model_used"]
