"""
Module 5 Automated Test Suite:
  - Category #4 Options Intelligence (`OPTIONS_CALL_CE`, `OPTIONS_PUT_PE`, `OPTIONS_VOL_REGIME`)
  - Chain Call Resistance / Put Support OI Walls, Max Pain, PCR-OI, IVR
  - Black-Scholes Probability of Profit (`compute_breakeven_pop_pct`) & Statutory Charge Deduction
  - F&O Ban Guard (`NO_TRADE_FNO_BAN`) & Defined-Risk Strategy Integration
  - `/api/scanner/options` (`<= 12` cap) and `/api/market/options/{symbol}` endpoints
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from backend.models.user import User
from backend.services.ml.model_registry import model_registry
from backend.services.options_engine import OptionsChainGenerator
from backend.services.options_intelligence import (
    compute_breakeven_pop_pct,
    compute_oi_walls_and_ivr,
    options_intelligence,
)


def _make_daily_bars(n: int = 80, start: float = 24000.0, slope: float = 18.0):
    dt0 = datetime(2026, 8, 1, tzinfo=timezone.utc)
    bars = []
    p = start
    for i in range(n):
        o = p
        c = max(20.0, p + slope + (4.0 if i % 2 == 0 else -2.0))
        h = max(o, c) + 25.0
        l = min(o, c) - 20.0
        bars.append({
            "timestamp": (dt0 + timedelta(days=i)).isoformat(),
            "open": round(o, 2),
            "high": round(h, 2),
            "low": round(l, 2),
            "close": round(c, 2),
            "volume": 3_000_000 + (i * 25_000),
        })
        p = c
    return bars


def test_options_models_loaded_and_registered():
    options_intelligence.reload()
    status = model_registry.get_registry_status()
    opt_slots = {s["slot_id"]: s for s in status["categories"]["OPTIONS"]}
    assert opt_slots["OPTIONS_CALL_CE"]["state"] == "ACTIVE_SPECIALIZED"
    assert opt_slots["OPTIONS_PUT_PE"]["state"] == "ACTIVE_SPECIALIZED"
    assert opt_slots["OPTIONS_VOL_REGIME"]["state"] == "ACTIVE_SPECIALIZED"


def test_oi_walls_ivr_and_pop_math():
    chain_data = OptionsChainGenerator.generate_chain("^NSEI", 24000.0, current_vix=16.5)
    walls = compute_oi_walls_and_ivr(chain_data, hv20=13.5, current_vix=16.5)
    assert walls["call_resistance_wall"] >= 23760.0
    assert walls["put_support_wall"] <= 24240.0
    assert 5.0 <= walls["iv_rank"] <= 99.0
    assert walls["iv_hv_spread"] == 3.0

    pop_itm = compute_breakeven_pop_pct(spot=24200.0, breakeven=24000.0, sigma=0.16, days_to_expiry=7, direction="BULLISH")
    pop_otm = compute_breakeven_pop_pct(spot=24000.0, breakeven=24500.0, sigma=0.16, days_to_expiry=7, direction="BULLISH")
    assert pop_itm > 60.0
    assert pop_otm < 35.0


def test_options_analysis_defined_risk_and_ban_shield():
    bars = _make_daily_bars(80, start=24000.0, slope=25.0)
    res = options_intelligence.analyze_option_setup(
        symbol="^NSEI",
        spot_price=24500.0,
        candles=bars,
        vix_level=16.0,
        fno_ban_active=False,
    )
    assert res is not None
    assert res["category"] == "OPTIONS"
    assert len(res["models_used"]) == 3
    assert res["active_model"] in ("lgb_options_ce.txt", "lgb_options_pe.txt", "lgb_options_vol.txt")
    assert 0.0 <= res["pop_net_theta_pct"] <= 100.0
    assert res["strategy"]["estimated_charges_inr"] == 80.0
    assert res["strategy"]["net_max_loss_per_lot_inr"] >= res["strategy"]["max_loss_per_lot"]

    banned = options_intelligence.analyze_option_setup(
        symbol="RELIANCE.NS",
        spot_price=1350.0,
        candles=bars,
        vix_level=18.0,
        fno_ban_active=True,
    )
    assert banned is not None
    assert banned["verdict"] == "NO_TRADE_FNO_BAN"
    assert banned["action"] == "HOLD"


def test_options_scanner_and_market_endpoints():
    from backend.api.auth import get_current_user
    from backend.main import app

    user = User(email="options@stockai.com", name="Options", hashed_password="x", is_active=True)

    async def _override_user():
        return user

    app.dependency_overrides[get_current_user] = _override_user
    bars = _make_daily_bars(80, start=24000.0, slope=20.0)
    try:
        with patch("backend.services.market_data.market_data_service.fetch_quotes_bulk", new=AsyncMock(return_value={
            "^NSEI": {"price": 24400.0, "change_pct": 1.2},
            "^NSEBANK": {"price": 52100.0, "change_pct": 1.4},
            "^INDIAVIX": {"price": 15.2},
        })), \
             patch("backend.services.market_data.market_data_service.fetch_candles", new=AsyncMock(return_value=bars)) as candle_mock, \
             patch("backend.services.market_data.market_data_service.fetch_quote", new=AsyncMock(return_value={"price": 24400.0})):
            client = TestClient(app)
            r1 = client.get("/api/scanner/options?limit=25")
            assert r1.status_code == 200
            b1 = r1.json()
            assert b1["category"] == "OPTIONS"
            assert b1["scanned"] <= 12
            assert candle_mock.await_count <= 12

            r2 = client.get("/api/market/options/NIFTY")
            assert r2.status_code == 200
            b2 = r2.json()
            assert "chain" in b2 and len(b2["chain"]) >= 15
            assert "options_intelligence" in b2
            assert b2["options_intelligence"]["category"] == "OPTIONS"
    finally:
        app.dependency_overrides.clear()
