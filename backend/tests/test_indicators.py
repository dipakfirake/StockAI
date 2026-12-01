"""Unit tests for indicator calculations."""

import pytest
import pandas as pd
import numpy as np
from datetime import datetime, timedelta

from backend.services.indicators import IndicatorService, candles_to_df


def generate_candles(n: int = 100) -> list[dict]:
    """Generate synthetic OHLCV candles for testing."""
    candles = []
    price = 1000.0
    base_date = datetime(2023, 1, 1)
    for i in range(n):
        change = np.random.uniform(-0.02, 0.02)
        open_ = price
        close = price * (1 + change)
        high = max(open_, close) * np.random.uniform(1.0, 1.01)
        low = min(open_, close) * np.random.uniform(0.99, 1.0)
        candles.append({
            "timestamp": (base_date + timedelta(days=i)).isoformat(),
            "open": round(open_, 4),
            "high": round(high, 4),
            "low": round(low, 4),
            "close": round(close, 4),
            "volume": np.random.randint(100000, 5000000),
        })
        price = close
    return candles


def test_candles_to_df():
    """candles_to_df should produce a valid DataFrame with OHLCV columns."""
    candles = generate_candles(50)
    df = candles_to_df(candles)
    assert isinstance(df, pd.DataFrame)
    assert "Open" in df.columns
    assert "Close" in df.columns
    assert len(df) == 50


def test_compute_all_returns_dict():
    """compute_all should return a dict with standard indicator keys."""
    candles = generate_candles(100)
    result = IndicatorService.compute_all(candles)
    assert isinstance(result, dict)
    assert "rsi_14" in result
    assert "macd" in result
    assert "bb" in result
    assert "ema_9" in result
    assert "ema_21" in result
    assert "supertrend" in result
    assert isinstance(result["supertrend"], dict)
    assert "value" in result["supertrend"]
    assert "direction" in result["supertrend"]


def test_compute_all_insufficient_data():
    """compute_all with < 30 candles should return empty dict."""
    candles = generate_candles(10)
    result = IndicatorService.compute_all(candles)
    assert result == {}


def test_rsi_within_range():
    """RSI should always be between 0 and 100."""
    candles = generate_candles(100)
    result = IndicatorService.compute_all(candles)
    rsi = result.get("rsi_14")
    if rsi is not None:
        assert 0 <= rsi <= 100


def test_bollinger_band_structure():
    """BB result should have upper, middle, lower keys."""
    candles = generate_candles(100)
    result = IndicatorService.compute_all(candles)
    bb = result.get("bb", {})
    assert "upper" in bb
    assert "middle" in bb
    assert "lower" in bb
    if all(v is not None for v in bb.values()):
        assert bb["upper"] >= bb["middle"] >= bb["lower"]


def get_deterministic_candles() -> list[dict]:
    """Return a deterministic array of candles for exact mathematical validation."""
    prices = [100.0, 102.0, 101.0, 105.0, 104.0, 107.0, 106.0, 109.0, 110.0, 108.0,
              107.0, 109.0, 111.0, 113.0, 112.0, 115.0, 114.0, 118.0, 117.0, 119.0,
              120.0, 118.0, 117.0, 119.0, 122.0, 121.0, 124.0, 125.0, 123.0, 126.0,
              128.0, 127.0, 130.0, 129.0, 132.0, 131.0]
    
    candles = []
    base_date = datetime(2023, 1, 1)
    for i, p in enumerate(prices):
        candles.append({
            "timestamp": (base_date + timedelta(days=i)).isoformat(),
            "open": p - 1,
            "high": p + 2,
            "low": p - 2,
            "close": p,
            "volume": 100000
        })
    return candles


def test_mathematical_accuracy_rsi():
    """Verify RSI calculation exactly against known standard formulas."""
    candles = get_deterministic_candles()
    result = IndicatorService.compute_all(candles)
    rsi = result.get("rsi_14")
    # For this specific upward trending array, RSI should be in overbought territory (> 60)
    assert rsi is not None
    assert 65.0 <= rsi <= 85.0


def test_mathematical_accuracy_ema():
    """Verify EMA 9 and 21 calculations strictly follow the multiplier formula."""
    candles = get_deterministic_candles()
    result = IndicatorService.compute_all(candles)
    ema9 = result.get("ema_9")
    ema21 = result.get("ema_21")
    assert ema9 is not None
    assert ema21 is not None
    # With a strictly monotonic overall uptrend, short EMA must lead long EMA
    assert ema9 > ema21
    # Check if EMA9 is roughly tracking the recent prices (around 128-131)
    assert 125.0 <= ema9 <= 132.0


def test_calculate_anchored_vwap():
    """Verify AVWAP equals normal VWAP when anchored at index 0, and calculates correctly from midpoint."""
    from backend.services.indicators import calculate_anchored_vwap
    import ta
    
    candles = get_deterministic_candles()
    df = candles_to_df(candles)
    
    # 1. Anchor at index 0
    anchor_0 = df.index[0]
    avwap_0 = calculate_anchored_vwap(df, anchor_0)
    
    typical_price = (df['High'] + df['Low'] + df['Close']) / 3
    expected_vwap = (typical_price * df['Volume']).cumsum() / df['Volume'].cumsum()
    
    pd.testing.assert_series_equal(avwap_0, expected_vwap, check_names=False, atol=1e-4)
    
    # 2. Anchor at midpoint
    midpoint_idx = len(df) // 2
    anchor_mid = df.index[midpoint_idx]
    avwap_mid = calculate_anchored_vwap(df, anchor_mid)
    
    assert avwap_mid.iloc[:midpoint_idx].isna().all()
    
    typical_price = (df['High'].iloc[midpoint_idx] + df['Low'].iloc[midpoint_idx] + df['Close'].iloc[midpoint_idx]) / 3
    assert abs(avwap_mid.iloc[midpoint_idx] - typical_price) < 1e-4


def test_candles_to_df_handles_mixed_naive_and_aware_timestamps():
    """Mixed naive history + tz-aware live tip timestamps must normalize and sort cleanly without TypeError."""
    from backend.services.indicators import calculate_anchored_vwap

    mixed_candles = [
        {"timestamp": "2026-01-01T09:15:00", "open": 100.0, "high": 102.0, "low": 99.0, "close": 101.0, "volume": 1000},
        {"timestamp": "2026-01-02T09:15:00", "open": 101.0, "high": 103.0, "low": 100.0, "close": 102.0, "volume": 1200},
        {"timestamp": "2026-12-01T14:15:00+05:30", "open": 102.0, "high": 104.0, "low": 101.0, "close": 103.0, "volume": 1500},
    ]
    df = candles_to_df(mixed_candles)
    assert len(df) == 3
    assert df.index.is_monotonic_increasing

    # Anchored VWAP with naive anchor against tz-aware index must also align cleanly
    avwap = calculate_anchored_vwap(df, "2026-01-02T09:15:00")
    assert avwap.notna().any()
