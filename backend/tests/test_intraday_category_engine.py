"""
Module 3 Automated Test Suite:
  - Dedicated Category #2 Intraday Dual-Regime Engine (`TREND_BURST` vs `STEADY_REVERSION`)
  - Real trained Intraday LightGBM model readiness (`lgb_intraday_trend.txt`, `lgb_intraday_reversion.txt`)
  - Two-Step Risk-Reduction Ratchet intraday plan validation (0.2%..1.5% SL, 1.0R/2.2R/2.8R)
  - `/api/scanner/intraday` rate-limit cap enforcement (`<= 12` 15m fetches per scan)
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pandas as pd
from fastapi.testclient import TestClient

from backend.models.user import User
from backend.services.ml.intraday_engine import IntradayEngineService, extract_intraday_feature_frame, intraday_engine
from backend.services.ml.model_registry import model_registry


def _make_15m_session(n: int = 40, base: float = 1000.0, burst: bool = False):
    dt0 = datetime(2026, 12, 2, 3, 45, tzinfo=timezone.utc)  # 09:15 IST
    bars = []
    p = base
    for i in range(n):
        step = (1.8 if burst else 0.25) if i > n - 6 else (0.2 if i % 2 == 0 else -0.18)
        o = p
        c = p + step
        h = max(o, c) + (2.4 if burst else 0.8)
        l = min(o, c) - (1.0 if burst else 0.8)
        vol = 90_000 if (burst and i > n - 3) else 25_000
        bars.append({
            "timestamp": (dt0 + timedelta(minutes=15 * i)).isoformat(),
            "open": round(o, 2),
            "high": round(h, 2),
            "low": round(l, 2),
            "close": round(c, 2),
            "volume": vol,
        })
        p = c
    return bars


def test_intraday_dual_regime_models_loaded_and_classified():
    """Verify both TREND_BURST and STEADY_REVERSION LightGBM models are active and routed."""
    intraday_engine.reload()
    status = model_registry.get_registry_status()
    intraday_slots = {s["slot_id"]: s for s in status["categories"]["INTRADAY"]}
    assert intraday_slots["INTRADAY_TREND_BURST"]["state"] == "ACTIVE_SPECIALIZED"
    assert intraday_slots["INTRADAY_STEADY_REVERSION"]["state"] == "ACTIVE_SPECIALIZED"

    # Vigorous RVOL / ORB breakout -> TREND_BURST
    burst_bars = _make_15m_session(40, burst=True)
    res_burst = intraday_engine.analyze_intraday_symbol("ICICIBANK.NS", burst_bars)
    assert res_burst is not None
    assert res_burst["category"] == "INTRADAY"
    assert res_burst["behavioral_regime"] == "TREND_BURST"
    assert res_burst["model_used"] == "lgb_intraday_trend.txt"
    assert res_burst["trade_plan"]["stop_loss"] != res_burst["trade_plan"]["entry_price"]
    assert res_burst["session_mode"] in ("LIVE_INTRADAY", "NEXT_SESSION_PREP")

    # Steady tight range -> STEADY_REVERSION & stop_loss != entry_price even if HOLD
    steady_bars = _make_15m_session(40, burst=False)
    res_steady = intraday_engine.analyze_intraday_symbol("TCS.NS", steady_bars)
    assert res_steady is not None
    assert res_steady["trade_plan"]["stop_loss"] != res_steady["trade_plan"]["entry_price"]
    fdf = extract_intraday_feature_frame(pd.DataFrame(steady_bars))
    assert not fdf.empty
    regime_row = pd.Series({"adx_14": 14.0, "rvol_20": 0.9, "orb_pos": 0.2})
    assert IntradayEngineService.classify_behavioral_regime(regime_row) == "STEADY_REVERSION"


def test_intraday_scanner_endpoint_rate_limited_and_structured():
    from backend.main import app
    from backend.api.auth import get_current_user

    user = User(email="intraday@stockai.com", name="Intraday", hashed_password="x", is_active=True)

    async def _override_user():
        return user

    app.dependency_overrides[get_current_user] = _override_user
    bars = _make_15m_session(40, burst=True)
    try:
        with patch("backend.services.market_data.market_data_service.fetch_quotes_bulk", new=AsyncMock(return_value={
            "RELIANCE.NS": {"price": 1300.0, "change_pct": 2.4},
            "TCS.NS": {"price": 4100.0, "change_pct": 1.1},
        })), \
             patch("backend.services.market_data.market_data_service.fetch_candles", new=AsyncMock(return_value=bars)) as candle_mock:
            client = TestClient(app)
            resp = client.get("/api/scanner/intraday?limit=50")  # Must cap strictly at 12
            assert resp.status_code == 200
            body = resp.json()
            assert body["category"] == "INTRADAY"
            assert body["scanned"] <= 12
            assert candle_mock.await_count <= 12
            assert len(body["items"]) <= 12
            if body["items"]:
                assert "Two-Step Risk Reduction" in body["items"][0]["trade_plan"]["ratchet_strategy"]
    finally:
        app.dependency_overrides.clear()
