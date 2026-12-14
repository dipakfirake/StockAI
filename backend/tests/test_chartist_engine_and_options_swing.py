from datetime import datetime, timedelta
import numpy as np
from backend.services.chartist_engine import compute_chartist_analysis
from backend.services.options_engine import OptionsChainGenerator


def _make_trend_candles(n: int = 90, slope: float = 0.45, breakout_last: bool = False):
    base_dt = datetime(2026, 1, 1)
    candles = []
    for i in range(n):
        base = 100.0 + i * slope + float(np.sin(i * 0.4) * 2.5)
        c_val = base + (6.5 if (breakout_last and i == n - 1) else 0.0)
        candles.append({
            "timestamp": (base_dt + timedelta(days=i)).strftime("%Y-%m-%dT00:00:00"),
            "open": base - 0.5,
            "high": max(base, c_val) + 1.2,
            "low": base - 1.2,
            "close": c_val,
            "volume": 500000 + (300000 if (breakout_last and i == n - 1) else 0),
        })
    return candles


def test_chartist_ascending_channel_and_breakout():
    candles = _make_trend_candles(90, slope=0.45, breakout_last=True)
    res = compute_chartist_analysis(candles)
    assert res["available"] is True
    assert len(res["trendlines"]) >= 1
    assert "projected_10d_price" in res["trendlines"][0]
    assert res["channel"]["direction"] == "ASCENDING"
    assert "upper_projected_10d" in res["channel"]
    assert res["pro_indicators"]["donchian_signal"] == "DONCHIAN_20_BREAKOUT_UP"
    assert "0.618" in res["fibonacci"]["levels"]
    assert "1.618_ext" in res["fibonacci"]["levels"]
    assert res["buy_zone"] is not None and res["sell_zone"] is not None
    assert res["buy_zone"]["stop_loss"] < res["buy_zone"]["low"] < res["buy_zone"]["high"]
    assert res["sell_zone"]["low"] > res["buy_zone"]["high"]


def test_chartist_descending_channel_resistance_veto():
    base_dt = datetime(2026, 1, 1)
    candles = []
    for i in range(70):
        mid = 200.0 - i * 0.65
        px = mid + (6.0 if i == 69 else float(np.sin(i * 0.5) * 3.0))
        candles.append({
            "timestamp": (base_dt + timedelta(days=i)).strftime("%Y-%m-%dT00:00:00"),
            "open": px - 0.5,
            "high": px + 0.8,
            "low": mid - 3.5,
            "close": px,
            "volume": 350000,
        })
    res = compute_chartist_analysis(candles)
    assert res["available"] is True
    assert res["channel"]["direction"] == "DESCENDING"
    assert res["chartist_veto_reason"] is not None
    assert res["swing_bias"] == "BEARISH_STRUCTURE"


def test_chartist_fibonacci_golden_pocket_and_insufficient_bars():
    short_res = compute_chartist_analysis([{"timestamp": "2026-10-01T00:00:00", "open": 100, "high": 102, "low": 99, "close": 101, "volume": 1000}] * 10)
    assert short_res["available"] is False

    # Build an impulse UP from 100 to 200 then pull back to ~144 (between 0.500=150 and 0.618=138.2)
    base_dt = datetime(2026, 1, 1)
    candles = []
    for i in range(60):
        px = 100.0 + i * 2.5 if i <= 40 else 200.0 - (i - 40) * 2.95
        candles.append({
            "timestamp": (base_dt + timedelta(days=i)).strftime("%Y-%m-%dT00:00:00"),
            "open": px - 0.5,
            "high": px + 1.0,
            "low": px - 1.0,
            "close": px,
            "volume": 400000,
        })
    res = compute_chartist_analysis(candles)
    assert res["available"] is True
    assert res["fibonacci"]["impulse_direction"] == "UP"
    assert res["fibonacci"]["in_golden_pocket"] is True


def test_options_recommend_strategy_uses_chartist_squeeze_and_channel():
    gen = OptionsChainGenerator()
    chain_data = gen.generate_chain(symbol="NIFTY", spot_price=25000.0, current_vix=14.5)
    rec_squeeze = gen.recommend_strategy(
        chain_data,
        action="HOLD",
        score=55.0,
        vix=14.5,
        ivr=25.0,
        chartist_context={
            "pro_indicators": {"squeeze": {"squeeze_on": True}},
            "channel": {"direction": "HORIZONTAL", "upper_now": 25400.0, "lower_now": 24600.0},
        },
    )
    assert rec_squeeze is not None
    assert "Straddle" in rec_squeeze["name"] or "Strangle" in rec_squeeze["name"]

    rec_bull = gen.recommend_strategy(
        chain_data,
        action="BUY",
        score=78.0,
        vix=14.5,
        ivr=35.0,
        chartist_context={
            "pro_indicators": {"squeeze": {"squeeze_on": False}},
            "channel": {"direction": "ASCENDING", "upper_now": 25300.0, "lower_now": 24750.0},
        },
    )
    assert rec_bull is not None
    assert "Call" in rec_bull["name"]
    sell_leg = next(l for l in rec_bull["legs"] if l["action"] == "SELL")
    assert sell_leg["strike"] == 25300
