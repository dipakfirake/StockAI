"""
Module 4 Automated Test Suite:
  - Category #3 Futures Engine (`FUTURES_INDEX` & `FUTURES_STOCK_OI`)
  - 4-Quadrant OI Buildup, Basis & Annualized Cost of Carry (CoC %), Rollover %
  - NSE MWPL >= 95% F&O Ban Guardrail + SPAN Margin / Overnight MTM Crash Reserve Risk Advisor
  - Official NSE UDiFF F&O Bhavcopy CSV parser (`parse_nse_fo_bhavcopy_csv`)
  - `/api/scanner/futures` (bounded `<= 14` cap) and `/api/market/futures/{symbol}` endpoints
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from backend.models.user import User
from backend.services.futures_engine import (
    classify_oi_quadrant,
    compute_futures_metrics,
    compute_futures_risk_advisor,
    futures_engine,
    parse_nse_fo_bhavcopy_csv,
)
from backend.services.ml.model_registry import model_registry


def _make_daily_bars(n: int = 80, start: float = 2000.0, slope: float = 4.5):
    dt0 = datetime(2026, 8, 1, tzinfo=timezone.utc)
    bars = []
    p = start
    for i in range(n):
        o = p
        c = max(10.0, p + slope + (1.2 if i % 2 == 0 else -0.6))
        h = max(o, c) + 8.0
        l = min(o, c) - 6.0
        bars.append({
            "timestamp": (dt0 + timedelta(days=i)).isoformat(),
            "open": round(o, 2),
            "high": round(h, 2),
            "low": round(l, 2),
            "close": round(c, 2),
            "volume": 2_500_000 + (i * 15_000),
        })
        p = c
    return bars


def test_futures_oi_quadrants_and_metrics():
    assert classify_oi_quadrant(1.4, 8.2) == "LONG_BUILDUP"
    assert classify_oi_quadrant(1.1, -4.0) == "SHORT_COVERING"
    assert classify_oi_quadrant(-1.5, 6.0) == "SHORT_BUILDUP"
    assert classify_oi_quadrant(-0.9, -5.5) == "LONG_UNWINDING"
    assert classify_oi_quadrant(0.0, 0.0) == "NEUTRAL_OI"

    m = compute_futures_metrics(
        spot_price=24000.0,
        futures_price=24120.0,
        days_to_expiry=15,
        near_oi=6_000_000,
        next_oi=4_000_000,
        oi_change_pct=7.5,
        price_change_pct=1.2,
        mwpl_used_pct=96.2,
    )
    assert m["basis_points"] == 120.0
    assert abs(m["basis_pct"] - 0.5) < 0.01
    assert m["cost_of_carry_annual_pct"] > 10.0
    assert m["oi_quadrant"] == "LONG_BUILDUP"
    assert m["rollover_pct"] == 40.0
    assert m["fno_ban_active"] is True
    assert m["mwpl_warning"] is True


def test_futures_risk_advisor_and_ban_guard():
    idx_risk = compute_futures_risk_advisor(
        symbol="^NSEI",
        futures_price=24100.0,
        atr_pct=0.012,
        is_index=True,
        ban_active=False,
    )
    assert idx_risk["estimated_margin_pct"] == 16.0
    assert idx_risk["tail_gap_stress_pct"] == 6.0
    assert idx_risk["verdict"] == "CLEAR"

    ban_risk = compute_futures_risk_advisor(
        symbol="RELIANCE.NS",
        futures_price=1350.0,
        atr_pct=0.035,
        is_index=False,
        ban_active=True,
    )
    assert ban_risk["estimated_margin_pct"] == 28.0
    assert ban_risk["tail_gap_stress_pct"] == 12.0
    assert ban_risk["verdict"] == "BLOCKED_FNO_BAN"


def test_parse_nse_fo_bhavcopy_csv():
    csv_sample = (
        "FinInstrmTp,TckrSymb,ClsPric,OpnIntrst,ChngInOpnIntrst\n"
        "FUTIDX,NIFTY,24150.5,12000000,1500000\n"
        "FUTIDX,NIFTY,24280.0,3000000,200000\n"
        "FUTSTK,RELIANCE,1310.25,45000000,-2500000\n"
        "OPTIDX,NIFTY,150.0,99000000,1000000\n"
    )
    parsed = parse_nse_fo_bhavcopy_csv(csv_sample)
    assert "NIFTY" in parsed and "RELIANCE" in parsed
    # Near-month (higher OI = 12,000,000) should win cleanly over next-month (3,000,000)
    assert parsed["NIFTY"]["oi"] == 12000000.0
    assert parsed["NIFTY"]["futures_price"] == 24150.5
    assert parsed["RELIANCE"]["oi_change_pct"] < 0


def test_futures_models_loaded_and_analyzed():
    futures_engine.reload()
    status = model_registry.get_registry_status()
    fut_slots = {s["slot_id"]: s for s in status["categories"]["FUTURES"]}
    assert fut_slots["FUTURES_INDEX"]["state"] == "ACTIVE_SPECIALIZED"
    assert fut_slots["FUTURES_STOCK_OI"]["state"] == "ACTIVE_SPECIALIZED"

    bars = _make_daily_bars(80, start=24000.0, slope=25.0)
    idx_res = futures_engine.analyze_futures_contract(symbol="^NSEI", candles=bars, oi_change_pct=6.5, mwpl_used_pct=40.0)
    assert idx_res is not None
    assert idx_res["category"] == "FUTURES"
    assert idx_res["sub_category"] == "INDEX_FUTURES"
    assert idx_res["model_used"] == "lgb_futures_index.txt"
    assert "flow_label" in idx_res["contract_metrics"]

    stk_banned = futures_engine.analyze_futures_contract(symbol="RELIANCE.NS", candles=bars, oi_change_pct=9.0, mwpl_used_pct=97.0)
    assert stk_banned is not None
    assert stk_banned["sub_category"] == "STOCK_FUTURES"
    assert stk_banned["model_used"] == "lgb_futures_stock.txt"
    assert stk_banned["contract_metrics"]["fno_ban_active"] is True
    assert stk_banned["action"] == "HOLD"


def test_futures_scanner_and_market_endpoints():
    from backend.api.auth import get_current_user
    from backend.main import app

    user = User(email="futures@stockai.com", name="Futures", hashed_password="x", is_active=True)

    async def _override_user():
        return user

    app.dependency_overrides[get_current_user] = _override_user
    bars = _make_daily_bars(80, start=1300.0, slope=3.5)
    try:
        with patch("backend.services.market_data.market_data_service.fetch_quotes_bulk", new=AsyncMock(return_value={
            "^NSEI": {"price": 24100.0, "change_pct": 1.1},
            "RELIANCE.NS": {"price": 1320.0, "change_pct": 1.8},
            "^INDIAVIX": {"price": 14.5},
        })), \
             patch("backend.services.market_data.market_data_service.fetch_candles", new=AsyncMock(return_value=bars)) as candle_mock, \
             patch("backend.services.market_data.market_data_service.fetch_quote", new=AsyncMock(return_value={"price": 1320.0})):
            client = TestClient(app)
            r1 = client.get("/api/scanner/futures?limit=30")
            assert r1.status_code == 200
            b1 = r1.json()
            assert b1["category"] == "FUTURES"
            assert b1["scanned"] <= 14
            assert candle_mock.await_count <= 14

            r2 = client.get("/api/market/futures/RELIANCE.NS?days_to_expiry=12")
            assert r2.status_code == 200
            b2 = r2.json()
            assert b2["category"] == "FUTURES"
            assert b2["sub_category"] == "STOCK_FUTURES"
            assert b2["contract_metrics"]["days_to_expiry"] == 12
    finally:
        app.dependency_overrides.clear()
