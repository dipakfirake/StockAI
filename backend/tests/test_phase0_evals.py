"""
Phase 0 Comprehensive Evals & Endpoint Security/Contract Regression Suite.

Covers:
  - Eval Harness Execution (EVAL-01..EVAL-10)
  - Selective EOD Redis Cleanup (preserving fyers_creds, rate limits, 12h info, auth jti)
  - analyze_market_bulk dict skip guard
  - Live VIX macro crash lock inside ScreenerService (no n_vix=15.0 hardcode)
  - AdvisoryPanel DO_NOT_ENTER hard-block + post-EV HOLD best_buy_eligible=False consistency
  - Swing Audit Stage-3 runner breathing room hitting T3 + .BO preservation
  - Fyers proportional historical chunking (no 2015-01-01 12-chunk explosion for 500 bars)
  - Full Endpoint Auth Guard (401/403 unauthenticated) & Contract Evals (heatmap, breadth, F&O, bounds)
"""

from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from backend.main import app
from backend.models.swing_audit import SwingTradeAudit, SwingTradeAuditCycle
from backend.services.eval_harness import _make_synthetic_ohlcv, run_phase0_eval_suite


@pytest.mark.asyncio
async def test_eval_harness_all_core_evals_pass():
    report = await run_phase0_eval_suite()
    failed = [r for r in report["results"] if not r["passed"]]
    assert report["total_evals"] == 10
    assert not failed, f"Core Evals failed: {json.dumps(failed, indent=2)}"


@pytest.mark.asyncio
async def test_eod_processing_selective_clear_preserves_creds_and_rate_limits():
    from backend.tasks.market_tasks import _eod_processing_async

    store = {
        "quote:RELIANCE.NS": '{"price": 1350}',
        "candles:RELIANCE.NS:1d:250:None:None": "[]",
        "candles_daily_base:2026-12-08:RELIANCE.NS:250": "[]",
        "candles_series:RELIANCE.NS:1d:500": "{}",
        "market:regime:v3": "{}",
        "stock:insight:v2:TCS.NS:1d:none": "{}",
        "screener_analysis:TCS.NS": "{}",
        "screener_results_NIFTY_50": "{}",
        "fyers_creds": '{"client_id":"x"}',
        "fyers:daily_count:2026-12-08": "450",
        "fyers:rate_limit:sliding_window": "1",
        "info:RELIANCE.NS": '{"roe": 0.15}',
        "news_v3:RELIANCE.NS": "[]",
        "ai_quota:user-1:2026-12-08": "3",
        "revoked_jti:abc123": "1",
        "bf:lock:1.2.3.4": "1",
    }
    flush_called = False

    class _FakeRedis:
        async def flushdb(self):
            nonlocal flush_called
            flush_called = True

        async def scan_iter(self, match="*", count=200):
            import fnmatch
            for k in list(store.keys()):
                if fnmatch.fnmatch(k, match):
                    yield k

        async def delete(self, *keys):
            for k in keys:
                store.pop(k, None)

    fake_r = _FakeRedis()
    with patch("backend.core.cache.get_redis", new_callable=AsyncMock, return_value=fake_r), \
         patch("backend.data.ingestion.candle_ingestion.NSE_NIFTY50_SYMBOLS", []), \
         patch("backend.data.ingestion.candle_ingestion.ingest_candles", new_callable=AsyncMock, return_value=0):
        await _eod_processing_async()

    assert flush_called is False
    for preserved in (
        "fyers_creds", "fyers:daily_count:2026-12-08", "fyers:rate_limit:sliding_window",
        "info:RELIANCE.NS", "news_v3:RELIANCE.NS", "ai_quota:user-1:2026-12-08",
        "revoked_jti:abc123", "bf:lock:1.2.3.4",
    ):
        assert preserved in store, f"Key {preserved} was improperly wiped!"
    for wiped in (
        "quote:RELIANCE.NS", "candles:RELIANCE.NS:1d:250:None:None", "market:regime:v3",
        "stock:insight:v2:TCS.NS:1d:none", "screener_results_NIFTY_50",
    ):
        assert wiped not in store, f"Transient key {wiped} was not cleaned!"


@pytest.mark.asyncio
async def test_analyze_market_bulk_skips_when_dict_cache_warm():
    from backend.tasks.market_tasks import _analyze_market_bulk_async

    warm_dict = {"all_results": [{"symbol": "TCS.NS"}], "buy_stocks": []}
    with patch("backend.core.cache.cache_get", new_callable=AsyncMock, side_effect=[None, warm_dict]), \
         patch("backend.data.ingestion.nse_scraper.nse_scraper.is_market_open", return_value=False), \
         patch("backend.services.screener.ScreenerService.run_screener", new_callable=AsyncMock) as mock_run:
        res = await _analyze_market_bulk_async()
    assert res == warm_dict
    mock_run.assert_not_called()


@pytest.mark.asyncio
async def test_screener_live_vix_crash_lock_and_bloat_stripping():
    from backend.services.screener import ScreenerService, _strip_bloat_from_result

    sample_bars = _make_synthetic_ohlcv(120, 24000.0, -0.004)
    fake_buy_item = {
        "symbol": "TCS.NS",
        "action": "BUY",
        "total_score": 82.0,
        "cap_segment": "LARGE_CAP",
        "indicators": {"ema_50": 4100.0},
        "trade_plan": {"current_price": 3950.0, "stop_loss": 3800.0, "best_buy_price": 3940.0, "target_price": 4300.0, "expected_value_pct": 2.5},
        "ml_score": {"score": "BUY", "latest_feature_vector": [0.1] * 48},
    }
    stripped = _strip_bloat_from_result({"buy_stocks": [fake_buy_item], "all_results": [fake_buy_item]})
    assert "latest_feature_vector" not in stripped["buy_stocks"][0]["ml_score"]

    with patch("backend.services.market_data.market_data_service.fetch_quotes_bulk", new_callable=AsyncMock,
               return_value={"^INDIAVIX": {"price": 31.2}, "TCS.NS": {"price": 3950.0}}), \
         patch("backend.services.market_data.market_data_service.fetch_candles", new_callable=AsyncMock, return_value=sample_bars), \
         patch("backend.services.screener.ScreenerService._analyze_symbol", new_callable=AsyncMock, return_value=fake_buy_item), \
         patch("backend.services.screener.cache_get", new_callable=AsyncMock, return_value=None), \
         patch("backend.services.screener.cache_set", new_callable=AsyncMock):
        out = await ScreenerService.run_screener(symbols=["TCS.NS"], force_refresh=True, pace_seconds=0.0)

    assert out["summary"]["macro_regime"] == "SEVERE_CRASH"
    assert out["summary"]["crash_lock_active"] is True
    assert out["buy_stocks"] == []


@pytest.mark.asyncio
async def test_screener_advisory_hard_block_and_hold_best_buy_consistency():
    from backend.services.screener import ScreenerService

    bars = _make_synthetic_ohlcv(140, 500.0, 0.005)
    for b in bars[-10:]:
        b["volume"] = 5_000_000
    bad_info = {
        "name": "Risky Corp",
        "sector": "Industrials",
        "roe": -0.18,
        "roce": -0.10,
        "debt_to_equity": 3.4,
        "current_ratio": 0.6,
        "ebitda": -1000000,
        "pe_ratio": -12.0,
        "market_cap": 10_000_000_000,
    }
    fake_ai = {
        "score": "BUY",
        "confidence": 0.72,
        "probabilities": {"buy": 0.68, "hold": 0.22, "sell": 0.10},
        "explanation": [],
        "latest_feature_vector": [0.2] * 48,
    }
    strong_ind = {
        "close": bars[-1]["close"],
        "ema_9": bars[-1]["close"] * 0.99,
        "ema_21": bars[-1]["close"] * 0.97,
        "ema_50": bars[-1]["close"] * 0.93,
        "ema_200": bars[-1]["close"] * 0.85,
        "sma_200": bars[-1]["close"] * 0.85,
        "rsi_14": 60.0,
        "adx_14": 30.0,
        "atr_14": bars[-1]["close"] * 0.02,
        "volume": 5_000_000,
        "vol_sma_20": 2_000_000,
        "price_return_5d": 0.04,
        "price_return_20d": 0.12,
        "rs_momentum_20d": 0.06,
        "bb": {"upper": bars[-1]["close"] * 1.06, "middle": bars[-1]["close"] * 0.98, "lower": bars[-1]["close"] * 0.92},
        "macd": {"macd": 3.0, "signal": 2.0, "histogram": 1.0},
        "supertrend": {"value": bars[-1]["close"] * 0.95, "direction": "up"},
    }
    strong_sig = [{"type": "BUY", "composite_rating": 92.0, "reason": "Bullish"}]

    with patch("backend.services.screener.cache_get", new_callable=AsyncMock, return_value=None), \
         patch("backend.services.screener.cache_set", new_callable=AsyncMock), \
         patch("backend.services.market_data.market_data_service.fetch_candles", new_callable=AsyncMock, return_value=bars), \
         patch("backend.services.market_data.market_data_service.fetch_quote", new_callable=AsyncMock, return_value={"price": bars[-1]["close"], "volume": 5_000_000}), \
         patch("backend.services.market_data.market_data_service.get_stock_info", new_callable=AsyncMock, return_value=bad_info), \
         patch("backend.services.market_data.market_data_service.fetch_corporate_events", new_callable=AsyncMock, return_value={}), \
         patch("backend.data.ingestion.news_scraper.fetch_stock_news", new_callable=AsyncMock, return_value=[]), \
         patch("backend.services.screener.ScreenerService._compute_symbol_scoring_sync", return_value=(strong_ind, strong_sig, fake_ai)):
        res = await ScreenerService._analyze_symbol("RISKY.NS", force_refresh=True)

    assert res["professional_advisory"]["consensus"] == "DO_NOT_ENTER"
    assert res["action"] == "HOLD"
    assert res["trade_plan"]["best_buy_eligible"] is False
    assert "Advisory Panel Hard-Block" in res["trade_plan"]["entry_advice"]


@pytest.mark.asyncio
async def test_swing_audit_stage3_breather_hits_target3_and_preserves_bo():
    from backend.services.swing_audit_service import SwingAuditService, add_trading_days

    today = date(2026, 11, 10)
    cycle = SwingTradeAuditCycle(
        id=uuid.uuid4(),
        cycle_number=9,
        from_date=today,
        to_date=add_trading_days(today, 11),
        status="ACTIVE",
    )
    audit = SwingTradeAudit(
        id=uuid.uuid4(),
        cycle_id=cycle.id,
        symbol="RUNNER.BO",
        recommendation_date=today,
        buy_price=Decimal("100.00"),
        target_price=Decimal("110.00"),
        stop_loss=Decimal("95.00"),
        target_1=Decimal("105.00"),
        target_2=Decimal("110.00"),
        target_3=Decimal("118.00"),
        status="IN_PROGRESS",
        allocated_capital=Decimal("100000.00"),
    )
    audit.daily_prices = []
    cycle.audits = [audit]

    # Day 1 hits T2 (110), Day 2 pulls back -1.5% below T2 (low=108.35 > 110*0.975=107.25!), Day 3 hits T3 (118.5)
    candles = [
        {"timestamp": today.isoformat(), "open": 100.0, "high": 110.5, "low": 99.5, "close": 109.5},
        {"timestamp": (today + timedelta(days=1)).isoformat(), "open": 109.5, "high": 110.2, "low": 108.35, "close": 109.0},
        {"timestamp": (today + timedelta(days=2)).isoformat(), "open": 110.0, "high": 118.5, "low": 109.5, "close": 118.2},
    ]

    mock_db = AsyncMock()
    mock_db.add = MagicMock()
    mock_exec = MagicMock()
    mock_exec.scalars.return_value.first.return_value = cycle
    mock_exec.scalars.return_value.all.return_value = [audit]
    mock_db.execute.return_value = mock_exec

    with patch("backend.services.market_data.market_data_service.fetch_candles", new_callable=AsyncMock, return_value=candles), \
         patch("backend.services.swing_audit_service.market_data_service.fetch_quotes_bulk", new_callable=AsyncMock, return_value={}), \
         patch("backend.services.swing_audit_service.market_data_service.fetch_quote", new_callable=AsyncMock, return_value=None), \
         patch.object(SwingAuditService, "generate_excel_workbook", new_callable=AsyncMock, return_value=Path("test.xlsx")):
        await SwingAuditService.update_daily_prices(mock_db, cycle.id)

    assert audit.status == "TARGET_3_ACHIEVED"
    assert float(audit.profit_loss_pct) >= 18.0

    # Verify track_batch_swing_trades keeps .BO intact
    mock_db2 = AsyncMock()
    mock_exec2 = MagicMock()
    mock_exec2.scalars.return_value.all.return_value = []
    mock_db2.execute.return_value = mock_exec2
    mock_db2.add = MagicMock()
    with patch.object(SwingAuditService, "get_or_create_active_cycle", new_callable=AsyncMock, return_value=cycle), \
         patch.object(SwingAuditService, "generate_excel_workbook", new_callable=AsyncMock, return_value=Path("test.xlsx")):
        await SwingAuditService.track_batch_swing_trades(
            mock_db2,
            [{"symbol": "TESTBSE.BO", "total_score": 80, "trade_plan": {"best_buy_price": 100.0, "target_price": 110.0, "stop_loss": 95.0}}],
        )
    added_objs = [call.args[0] for call in mock_db2.add.call_args_list]
    assert any(getattr(o, "symbol", "") == "TESTBSE.BO" for o in added_objs)


@pytest.mark.asyncio
async def test_fyers_chunk_count_for_limit_500_is_bounded():
    from backend.services.market_data import MarketDataService

    seen_ranges = []
    fake_fyers = MagicMock()

    def _hist(data):
        seen_ranges.append((data["range_from"], data["range_to"]))
        return {"s": "ok", "candles": []}

    fake_client = AsyncMock()
    fake_client.get = AsyncMock(return_value=MagicMock(status_code=404))
    fake_ctx = AsyncMock()
    fake_ctx.__aenter__.return_value = fake_client

    fake_fyers.history = _hist
    with patch("backend.core.cache.cache_get", new_callable=AsyncMock, return_value=None), \
         patch("backend.core.cache.cache_set", new_callable=AsyncMock), \
         patch.object(MarketDataService, "check_credentials_changed", new_callable=AsyncMock), \
         patch.object(MarketDataService, "acquire_fyers_rate_budget_slot", new_callable=AsyncMock, return_value=True), \
         patch.object(MarketDataService, "_get_fyers_client", new_callable=AsyncMock, return_value=fake_fyers), \
         patch("httpx.AsyncClient", return_value=fake_ctx), \
         patch.object(MarketDataService, "_fetch_yf_candles_sync", return_value=[]):
        MarketDataService._fyers_token_valid = True
        MarketDataService._fyers_cooldown_until = 0.0
        await MarketDataService.fetch_candles("TCS.NS", "1d", limit=500)

    assert 1 <= len(seen_ranges) <= 4, f"Expected <=4 chunks for limit=500, got {len(seen_ranges)}: {seen_ranges}"


def test_endpoints_enforce_authentication_and_contracts():
    from types import SimpleNamespace
    from backend.core.auth import get_current_user, require_pro_tier
    from backend.core.database import get_db

    client = TestClient(app)

    protected_gets = [
        "/api/stocks/TCS/ai-score",
        "/api/stocks/TCS/volume-profile",
        "/api/stocks/TCS/candles",
        "/api/ai/score/TCS",
        "/api/ai/scan?symbols=TCS",
        "/api/market/breadth",
        "/api/market/india-intelligence",
        "/api/market/heatmap",
        "/api/market/options/NIFTY",
        "/api/market/futures/NIFTY",
        "/api/scanner/intraday",
        "/api/scanner/futures",
        "/api/scanner/options",
        "/api/swing-audit/download-latest-file",
        "/api/admin/models/status",
    ]
    for path in protected_gets:
        resp = client.get(path)
        assert resp.status_code in (401, 403), f"Expected auth block on GET {path}, got {resp.status_code}"

    # Authenticated functional & parameter bound evals
    fake_user = SimpleNamespace(id="u-eval", email="eval@test.com", subscription_tier="PRO", is_admin=False)
    fake_db = AsyncMock()
    app.dependency_overrides[get_current_user] = lambda: fake_user
    app.dependency_overrides[require_pro_tier] = lambda: fake_user
    app.dependency_overrides[get_db] = lambda: fake_db
    try:
        # 1. Bounded query validator rejects num_bins=999 cleanly
        r_bad_vp = client.get("/api/stocks/TCS/volume-profile?num_bins=999")
        assert r_bad_vp.status_code == 422

        # 2. Heatmap populates genuine market_cap instead of empty/1e12 default
        with patch("backend.api.market.cache_get", new_callable=AsyncMock, return_value=None), \
             patch("backend.api.market.cache_set", new_callable=AsyncMock), \
             patch("backend.api.market.market_data_service.fetch_quotes_bulk", new_callable=AsyncMock,
                   return_value={"RELIANCE.NS": {"symbol": "RELIANCE.NS", "price": 1350.0, "change_pct": 1.1}}):
            r_hm = client.get("/api/market/heatmap")
            assert r_hm.status_code == 200
            hm_items = r_hm.json().get("heatmap") or []
            assert hm_items and hm_items[0]["market_cap"] > 5_000_000_000_000

        # 3. Breadth computes real 200-EMA % from candles (not static 68.0)
        bars_210 = _make_synthetic_ohlcv(210, 1000.0, 0.004)
        with patch("backend.api.market.cache_get", new_callable=AsyncMock, return_value=None), \
             patch("backend.api.market.cache_set", new_callable=AsyncMock), \
             patch("backend.api.market.market_data_service.fetch_quotes_bulk", new_callable=AsyncMock,
                   return_value={"RELIANCE.NS": {"price": 1400.0, "change": 10.0}, "TCS.NS": {"price": 2600.0, "change": -5.0}}), \
             patch("backend.data.ingestion.bhavcopy_service.bhavcopy_service.prefetch_local_daily_candles", new_callable=AsyncMock,
                   return_value={f"S{i}.NS": bars_210 for i in range(6)}):
            r_br = client.get("/api/market/breadth")
            assert r_br.status_code == 200
            assert r_br.json()["pct_above_200ema"] == 100.0
            assert r_br.json()["pct_above_200ema_estimated"] is False

        # 4. Options route passes effective_iv uniformly into generated chain
        bars_90 = _make_synthetic_ohlcv(90, 2500.0, 0.002)
        with patch("backend.api.market.cache_get", new_callable=AsyncMock, return_value=None), \
             patch("backend.api.market.cache_set", new_callable=AsyncMock), \
             patch("backend.api.market.market_data_service.fetch_quote", new_callable=AsyncMock,
                   side_effect=[{"price": 2500.0}, {"price": 12.5}]), \
             patch("backend.api.market.market_data_service.fetch_candles", new_callable=AsyncMock, return_value=bars_90):
            r_opt = client.get("/api/market/options/RELIANCE")
            assert r_opt.status_code == 200
            opt_body = r_opt.json()
            assert opt_body["effective_iv"] == opt_body["options_intelligence"]["vix_level"]
            assert opt_body["lot_size"] == 500
            assert opt_body["is_simulated_chain"] is True

        # 5. download-latest-file forwards current_user properly (no Depends object leak)
        with patch("backend.api.swing_audit.download_latest_audit_excel", new_callable=AsyncMock, return_value={"ok": True}) as mock_dl:
            r_dl = client.get("/api/swing-audit/download-latest-file")
            assert r_dl.status_code == 200
            assert mock_dl.call_args.kwargs.get("current_user") == fake_user
    finally:
        app.dependency_overrides.clear()
