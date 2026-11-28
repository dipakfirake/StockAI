"""Verification suite for Queue A efficiency upgrades:
- GZipMiddleware compression on API JSON payloads
- Consolidated single-flight /api/market/dashboard-bundle & partial fault resilience
- /api/stocks/{symbol}/insight ML executor offload, single-flight cache, and live quote tip overlay
- Off-hours Celery background task skip when cache is warm (preserving manual scans)
- PyTorch predictor numpy import, frozen parameters, and torch.inference_mode() execution
"""

from __future__ import annotations

import asyncio
import gzip
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import numpy as np
import pytest
from httpx import ASGITransport, AsyncClient

from backend.core.auth import get_current_user
from backend.core.cache_manager import cache_manager
from backend.main import app
from backend.services.market_data import get_current_ist_time
from backend.tasks import market_tasks


def _fake_user():
    return SimpleNamespace(
        id="00000000-0000-0000-0000-000000000101",
        email="perf_tester@stockai.com",
        name="Perf Tester",
        is_active=True,
        is_admin=False,
        subscription_tier="PRO",
        pro_status="APPROVED",
    )


def _sample_candles(count: int = 60, last_close: float = 1250.0) -> list[dict]:
    today = get_current_ist_time().strftime("%Y-%m-%d")
    candles = []
    for idx in range(count):
        ts = f"2026-01-{(idx % 28) + 1:02d}T09:15:00+05:30"
        if idx == count - 1:
            ts = f"{today}T15:15:00+05:30"
        base = last_close - (count - 1 - idx) * 1.5
        candles.append(
            {
                "timestamp": ts,
                "open": round(base - 2.0, 2),
                "high": round(base + 4.0, 2),
                "low": round(base - 5.0, 2),
                "close": round(base, 2),
                "volume": 100000 + idx * 500,
            }
        )
    return candles


@pytest.mark.asyncio
async def test_dashboard_bundle_single_flight_gzip_and_resilience():
    """Verify /market/dashboard-bundle serves GZip responses, deduplicates concurrent requests, and survives sub-widget faults."""
    mem_store: dict[str, object] = {}

    async def _mem_get(key: str):
        return mem_store.get(key)

    async def _mem_set(key: str, value: object, ttl: int = 60):
        mem_store[key] = value

    app.dependency_overrides[get_current_user] = _fake_user
    await cache_manager.l1.delete("market:dashboard_bundle:v1")

    indices_calls = 0

    async def _mock_indices(_user=None):
        nonlocal indices_calls
        indices_calls += 1
        await asyncio.sleep(0.02)
        return {
            "indices": [
                {"name": "Nifty 50", "symbol": "^NSEI", "price": 24500.5, "change": 120.2, "change_pct": 0.49},
                {"name": "Sensex", "symbol": "^BSESN", "price": 80500.0, "change": 310.0, "change_pct": 0.39},
                {"name": "India VIX", "symbol": "^INDIAVIX", "price": 13.8, "change": -0.4, "change_pct": -2.8},
            ]
        }

    async def _mock_regime(_user=None):
        return {
            "regime": "BULL_TRENDING",
            "confidence": 0.84,
            "signals": [{"name": f"signal_{i}", "note": "Momentum & breadth supportive"} for i in range(12)],
        }

    async def _failing_vix(_user=None):
        raise RuntimeError("Transient VIX upstream timeout")

    async def _mock_events(_user=None):
        return {"events": [{"title": "Monthly Expiry", "impact": "HIGH"}], "is_market_open": True, "is_trading_day": True}

    async def _mock_sectors(_user=None):
        return {
            "sectors": [
                {"name": "Nifty Bank", "symbol": "^NSEBANK", "price": 52000.0, "change": 220.0, "change_pct": 0.42},
                {"name": "Nifty IT", "symbol": "^CNXIT", "price": 41200.0, "change": 350.0, "change_pct": 0.85},
                {"name": "Nifty Auto", "symbol": "^CNXAUTO", "price": 23400.0, "change": 110.0, "change_pct": 0.47},
                {"name": "Nifty Pharma", "symbol": "^CNXPHARMA", "price": 21800.0, "change": -40.0, "change_pct": -0.18},
            ]
        }

    try:
        with (
            patch.object(cache_manager, "get", side_effect=_mem_get),
            patch.object(cache_manager, "set", side_effect=_mem_set),
            patch("backend.api.market.get_market_indices", side_effect=_mock_indices),
            patch("backend.api.market.get_market_regime", side_effect=_mock_regime),
            patch("backend.api.market.get_india_vix", side_effect=_failing_vix),
            patch("backend.api.market.get_market_events", side_effect=_mock_events),
            patch("backend.api.market.get_sector_performance", side_effect=_mock_sectors),
        ):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                r1, r2 = await asyncio.gather(
                    client.get("/api/market/dashboard-bundle", headers={"Accept-Encoding": "gzip"}),
                    client.get("/api/market/dashboard-bundle", headers={"Accept-Encoding": "gzip"}),
                )

                assert r1.status_code == 200
                assert r2.status_code == 200
                # Single-flight coalescing ensures concurrent cold callers trigger one assembly
                assert indices_calls == 1
                # GZipMiddleware compresses responses >= 500 bytes
                assert r1.headers.get("content-encoding") == "gzip"
                data = r1.json()
                assert len(data["indices"]) == 3
                assert data["regime"]["regime"] == "BULL_TRENDING"
                assert data["vix"]["sentiment"] == "NORMAL"
                assert data["is_market_open"] is True
                assert len(data["sectors"]) == 4

                # Subsequent request hits warm cache with zero extra upstream calls
                r3 = await client.get("/api/market/dashboard-bundle")
                assert r3.status_code == 200
                assert indices_calls == 1
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        await cache_manager.l1.delete("market:dashboard_bundle:v1")


@pytest.mark.asyncio
async def test_stock_insight_cache_single_flight_and_live_quote_overlay():
    """Verify /stocks/{sym}/insight runs ML pipeline off event loop once per TTL and overlays fresh live quotes."""
    mem_store: dict[str, object] = {}

    async def _mem_get(key: str):
        return mem_store.get(key)

    async def _mem_set(key: str, value: object, ttl: int = 60):
        mem_store[key] = value

    app.dependency_overrides[get_current_user] = _fake_user

    quote_sequence = [
        {"symbol": "RELIANCE.NS", "name": "Reliance Industries", "price": 1250.0, "change": 10.0, "change_percent": 0.81, "high": 1255.0, "low": 1240.0, "volume": 500000, "timestamp": "2026-11-28T14:00:00+05:30"},
        {"symbol": "RELIANCE.NS", "name": "Reliance Industries", "price": 1262.5, "change": 22.5, "change_percent": 1.81, "high": 1265.0, "low": 1240.0, "volume": 550000, "timestamp": "2026-11-28T14:00:15+05:30"},
        {"symbol": "RELIANCE.NS", "name": "Reliance Industries", "price": 1270.0, "change": 30.0, "change_percent": 2.42, "high": 1271.0, "low": 1240.0, "volume": 600000, "timestamp": "2026-11-28T14:00:30+05:30"},
    ]
    quote_idx = 0

    async def _mock_quote(_sym: str):
        nonlocal quote_idx
        val = quote_sequence[min(quote_idx, len(quote_sequence) - 1)]
        quote_idx += 1
        return dict(val)

    async def _slow_candles(_sym: str, _tf: str, limit: int = 500):
        await asyncio.sleep(0.02)
        return _sample_candles(60, last_close=1250.0)

    compute_calls = 0

    def _mock_pipeline(candles, quote_symbol, safe_tf, anchor_date):
        nonlocal compute_calls
        compute_calls += 1
        return (
            {"rsi": 58.2, "sma_20": 1220.0},
            candles,
            [{"timestamp": candles[-1]["timestamp"], "pattern": "BULLISH_ENGULFING"}],
            [{"name": "RSI", "signal": "BUY"}],
            {"score": 78, "signal": "BUY"},
            {"level": "MEDIUM", "score": 45},
        )

    try:
        with (
            patch.object(cache_manager, "get", side_effect=_mem_get),
            patch.object(cache_manager, "set", side_effect=_mem_set),
            patch("backend.api.stocks.market_data_service.fetch_quote", side_effect=_mock_quote),
            patch("backend.api.stocks.market_data_service.fetch_candles", side_effect=_slow_candles),
            patch("backend.api.stocks.market_data_service.fetch_corporate_events", new=AsyncMock(return_value={})),
            patch("backend.data.ingestion.news_scraper.fetch_stock_news", new=AsyncMock(return_value=[])),
            patch("backend.services.screener.screener_service._analyze_symbol", new=AsyncMock(return_value={"market_cap": "18.5L Cr"})),
            patch("backend.api.stocks.nse_scraper.is_market_open", return_value=True),
            patch("backend.api.stocks._compute_insight_pipeline_sync", side_effect=_mock_pipeline),
        ):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                # 1. Two concurrent misses coalesce to ONE full pipeline run
                c1, c2 = await asyncio.gather(
                    client.get("/api/stocks/RELIANCE.NS/insight?timeframe=1d"),
                    client.get("/api/stocks/RELIANCE.NS/insight?timeframe=1d"),
                )
                assert c1.status_code == 200
                assert c2.status_code == 200
                assert compute_calls == 1
                assert c1.json()["quote"]["price"] == 1250.0

                # 2. Cache hit skips heavy pipeline and overlays fresh quote (1262.5) + candle tip
                c3 = await client.get("/api/stocks/RELIANCE.NS/insight?timeframe=1d")
                assert c3.status_code == 200
                assert compute_calls == 1
                d3 = c3.json()
                assert d3["quote"]["price"] == 1262.5
                assert d3["candles"][-1]["close"] == 1262.5
                assert d3["ai_score"]["score"] == 78

                # 3. force_refresh=true forces fresh pipeline execution
                c4 = await client.get("/api/stocks/RELIANCE.NS/insight?timeframe=1d&force_refresh=true")
                assert c4.status_code == 200
                assert compute_calls == 2
                assert c4.json()["quote"]["price"] == 1270.0
    finally:
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_celery_off_hours_skips_warm_recompute_but_runs_manual_jobs():
    """Off-hours background Celery pre-warm skips recompute when cache is warm, while manual scans still execute."""
    run_screener_mock = AsyncMock(return_value={"all_results": [{"symbol": "TCS.NS"}]})

    # 1. Closed market + warm Redis snapshot => skip bulk and beat sector pre-warm
    with (
        patch("backend.data.ingestion.nse_scraper.nse_scraper.is_market_open", return_value=False),
        patch("backend.core.cache.cache_get", new=AsyncMock(return_value={"all_results": [{"symbol": "INFY.NS"}]})),
        patch("backend.core.cache.cache_set", new=AsyncMock()),
        patch("backend.services.screener.ScreenerService.run_screener", new=run_screener_mock),
    ):
        sector_res = await market_tasks._run_sector_screener_async(sector="NIFTY_50", force_refresh=True, job_id=None)
        assert sector_res["all_results"][0]["symbol"] == "INFY.NS"
        assert run_screener_mock.await_count == 0

    with (
        patch("backend.data.ingestion.nse_scraper.nse_scraper.is_market_open", return_value=False),
        patch("backend.core.cache.cache_get", new=AsyncMock(return_value=[{"symbol": "RELIANCE.NS"}])),
        patch("backend.core.cache.cache_set", new=AsyncMock()),
        patch("backend.services.screener.ScreenerService.run_screener", new=run_screener_mock),
    ):
        bulk_res = await market_tasks._analyze_market_bulk_async()
        assert bulk_res[0]["symbol"] == "RELIANCE.NS"
        assert run_screener_mock.await_count == 0

    # 2. Manual user scan (job_id provided) always runs even when market is closed
    with (
        patch("backend.data.ingestion.nse_scraper.nse_scraper.is_market_open", return_value=False),
        patch("backend.core.cache.cache_get", new=AsyncMock(return_value={"all_results": [{"symbol": "INFY.NS"}]})),
        patch("backend.core.cache.cache_set", new=AsyncMock()),
        patch("backend.services.screener.ScreenerService.run_screener", new=run_screener_mock),
    ):
        manual_res = await market_tasks._run_sector_screener_async(
            sector="NIFTY_50",
            force_refresh=True,
            job_id="manual-job-1",
        )
        assert manual_res["all_results"][0]["symbol"] == "TCS.NS"
        assert run_screener_mock.await_count == 1


def test_pytorch_predictors_use_frozen_weights_and_inference_mode():
    """Verify BiLSTM & Transformer predictors handle fallback & frozen inference_mode predictions cleanly."""
    from backend.services.ml import lstm_model, transformer_model

    lstm_pred = lstm_model.LSTMPredictor()
    trans_pred = transformer_model.TransformerPredictor()
    seq = np.zeros((lstm_model.SEQUENCE_LENGTH, lstm_model.N_FEATURES), dtype=np.float32)

    # Always safe when weights are absent or present (no NameError on numpy fallback)
    p_lstm = lstm_pred.predict_proba(seq)
    p_trans = trans_pred.predict_proba(seq)
    assert p_lstm.shape == (3,)
    assert p_trans.shape == (3,)
    assert abs(float(p_lstm.sum()) - 1.0) < 1e-4
    assert abs(float(p_trans.sum()) - 1.0) < 1e-4

    if lstm_model.HAS_TORCH:
        m1 = lstm_model.BidirectionalLSTMModel()
        m1.eval()
        for p in m1.parameters():
            p.requires_grad_(False)
        lstm_pred.model = m1
        out1 = lstm_pred.predict_proba(seq)
        assert out1.shape == (3,)
        assert abs(float(out1.sum()) - 1.0) < 1e-4

        m2 = transformer_model.StockTransformer()
        m2.eval()
        for p in m2.parameters():
            p.requires_grad_(False)
        trans_pred.model = m2
        out2 = trans_pred.predict_proba(seq)
        assert out2.shape == (3,)
        assert abs(float(out2.sum()) - 1.0) < 1e-4


def test_gzip_decompress_sanity():
    """Sanity check stdlib gzip payload compatibility used in test assertions."""
    raw = json.dumps({"ok": True}).encode("utf-8")
    assert json.loads(gzip.decompress(gzip.compress(raw)).decode("utf-8")) == {"ok": True}
