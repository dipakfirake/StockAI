"""
Automated Pro Chartist Engine (`backend/services/chartist_engine.py`).

Replicates what professional human chartists draw and evaluate on price charts:
  1. Auto-Trendlines (Support & Resistance rails with exact time/price endpoints)
  2. Parallel Channels (Ascending / Descending / Horizontal + breakout & position %)
  3. Classical Multi-Bar Chart Patterns (Double Top/Bottom, H&S / Inv H&S,
     Ascending/Descending/Symmetrical Triangles, Bull/Bear Flags)
  4. Auto-Fibonacci Retracements (0.236, 0.382, 0.500, 0.618 Golden Pocket, 0.786)
     & Extensions (1.272, 1.618)
  5. RSI & MACD Histogram Bullish/Bearish Divergences
  6. Pro Indicators (Ichimoku Cloud, BB/KC Squeeze, Donchian 20/55, CPR/Camarilla Pivots,
     NR4/NR7 Inside Bars, and multi-bar Candlestick Patterns)
  7. Unified Swing Confluence & Options (CE/PE) Structural Bias

100% deterministic, zero external API calls, safe for bounded ML executor.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple
import numpy as np
import pandas as pd

from backend.services.advanced_indicators import AdvancedIndicators
from backend.services.indicators import candles_to_df


def _bar_time(candle: dict, idx: int) -> Any:
    ts = candle.get("timestamp") or candle.get("time") or candle.get("date")
    if isinstance(ts, str) and len(ts) >= 10:
        return ts[:10]
    return idx


def _find_swing_pivots(
    highs: np.ndarray, lows: np.ndarray, order: int = 4
) -> Tuple[List[int], List[int]]:
    """Return indices of local swing highs and swing lows."""
    n = len(highs)
    swing_highs: List[int] = []
    swing_lows: List[int] = []
    if n < (2 * order + 1):
        return swing_highs, swing_lows
    for i in range(order, n - order):
        win_h = highs[i - order : i + order + 1]
        win_l = lows[i - order : i + order + 1]
        if highs[i] >= np.max(win_h) and np.sum(win_h == highs[i]) == 1:
            swing_highs.append(i)
        if lows[i] <= np.min(win_l) and np.sum(win_l == lows[i]) == 1:
            swing_lows.append(i)
    return swing_highs, swing_lows


def _fit_trendline(
    pivots: List[int], values: np.ndarray, candles: List[dict], is_upper: bool
) -> Optional[Dict[str, Any]]:
    """Fit a clean 2-point or regression trendline through recent swing pivots."""
    n = len(values)
    if len(pivots) < 2 or n < 10:
        return None
    pts = pivots[-4:] if len(pivots) >= 4 else pivots[-2:]
    x = np.asarray(pts, dtype=float)
    y = np.asarray([values[i] for i in pts], dtype=float)
    if np.ptp(x) <= 0:
        return None
    slope, intercept = np.polyfit(x, y, 1)
    # Anchor line cleanly to extreme outer touches so resistance sits above highs / support below lows
    residuals = y - (slope * x + intercept)
    if is_upper:
        intercept += float(np.max(residuals))
    else:
        intercept += float(np.min(residuals))

    start_i = int(pts[0])
    end_i = n - 1
    p_start = float(slope * start_i + intercept)
    p_end = float(slope * end_i + intercept)
    p_proj_5 = float(slope * (end_i + 5) + intercept)
    p_proj_10 = float(slope * (end_i + 10) + intercept)
    slope_pct_per_bar = (float(slope) / max(1e-6, p_start)) * 100.0
    return {
        "kind": "RESISTANCE_TRENDLINE" if is_upper else "SUPPORT_TRENDLINE",
        "start_index": start_i,
        "end_index": end_i,
        "start_time": _bar_time(candles[start_i], start_i),
        "end_time": _bar_time(candles[end_i], end_i),
        "start_price": round(p_start, 2),
        "end_price": round(p_end, 2),
        "projected_5d_price": round(max(0.05, p_proj_5), 2),
        "projected_10d_price": round(max(0.05, p_proj_10), 2),
        "slope_pct_per_bar": round(slope_pct_per_bar, 4),
    }


def _compute_channel(
    candles: List[dict],
    closes: np.ndarray,
    highs: np.ndarray,
    lows: np.ndarray,
    lookback: int = 60,
) -> Dict[str, Any]:
    """Compute linear-regression parallel channel and breakout status."""
    n = len(closes)
    lb = min(lookback, n)
    start_i = n - lb
    x = np.arange(lb, dtype=float)
    y = closes[start_i:]
    slope, intercept = np.polyfit(x, y, 1)
    mid = slope * x + intercept
    upper_off = float(np.max(highs[start_i:] - mid))
    lower_off = float(np.min(lows[start_i:] - mid))

    upper_start = float(mid[0] + upper_off)
    upper_end = float(mid[-1] + upper_off)
    lower_start = float(mid[0] + lower_off)
    lower_end = float(mid[-1] + lower_off)
    curr_c = float(closes[-1])
    width = max(1e-6, upper_end - lower_end)
    pos_pct = float(np.clip(((curr_c - lower_end) / width) * 100.0, -25.0, 125.0))
    width_pct = (width / max(1e-6, curr_c)) * 100.0
    slope_pct = (float(slope) / max(1e-6, float(mid[0]))) * 100.0

    if slope_pct > 0.08:
        direction = "ASCENDING"
    elif slope_pct < -0.08:
        direction = "DESCENDING"
    else:
        direction = "HORIZONTAL"

    # Breakout / position status
    prev_c = float(closes[-2]) if n >= 2 else curr_c
    prev_upper = float(mid[-2] + upper_off) if lb >= 2 else upper_end
    prev_lower = float(mid[-2] + lower_off) if lb >= 2 else lower_end

    if curr_c > upper_end * 1.003 and prev_c <= prev_upper * 1.005:
        status = "BREAKOUT_ABOVE_CHANNEL"
    elif curr_c < lower_end * 0.997 and prev_c >= prev_lower * 0.995:
        status = "BREAKDOWN_BELOW_CHANNEL"
    elif pos_pct >= 88.0:
        status = "NEAR_CHANNEL_RESISTANCE"
    elif pos_pct <= 15.0:
        status = "NEAR_CHANNEL_SUPPORT"
    else:
        status = f"INSIDE_{direction}_CHANNEL"

    upper_proj_10 = float((slope * (lb - 1 + 10) + intercept) + upper_off)
    lower_proj_10 = float((slope * (lb - 1 + 10) + intercept) + lower_off)
    t_start = _bar_time(candles[start_i], start_i)
    t_end = _bar_time(candles[-1], n - 1)
    return {
        "direction": direction,
        "status": status,
        "slope_pct_per_bar": round(slope_pct, 4),
        "channel_width_pct": round(width_pct, 2),
        "channel_position_pct": round(pos_pct, 1),
        "upper_now": round(upper_end, 2),
        "lower_now": round(lower_end, 2),
        "upper_projected_10d": round(max(0.05, upper_proj_10), 2),
        "lower_projected_10d": round(max(0.05, lower_proj_10), 2),
        "mid_now": round(float(mid[-1]), 2),
        "upper_line": {"start_time": t_start, "start_price": round(upper_start, 2), "end_time": t_end, "end_price": round(upper_end, 2)},
        "lower_line": {"start_time": t_start, "start_price": round(lower_start, 2), "end_time": t_end, "end_price": round(lower_end, 2)},
    }


def _detect_chart_patterns(
    candles: List[dict],
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    swing_highs: List[int],
    swing_lows: List[int],
) -> List[Dict[str, Any]]:
    """Detect classical multi-bar chart patterns with neckline, measured target, and SL."""
    patterns: List[Dict[str, Any]] = []
    n = len(closes)
    curr_c = float(closes[-1])

    # 1. Double Bottom (W)
    if len(swing_lows) >= 2:
        l1, l2 = swing_lows[-2], swing_lows[-1]
        if (l2 - l1) >= 5 and (n - l2) <= 25:
            p1, p2 = float(lows[l1]), float(lows[l2])
            if abs(p1 - p2) / max(1e-6, min(p1, p2)) <= 0.03:
                neck = float(np.max(highs[l1 : l2 + 1]))
                height = max(0.01, neck - min(p1, p2))
                if curr_c >= min(p1, p2) * 0.99:
                    conf = 0.80 if curr_c >= neck else 0.65
                    patterns.append({
                        "pattern": "DOUBLE_BOTTOM",
                        "label": "Double Bottom (W)",
                        "direction": "BULLISH",
                        "confidence": conf,
                        "neckline": round(neck, 2),
                        "target": round(neck + height, 2),
                        "invalidation_sl": round(min(p1, p2) * 0.985, 2),
                        "points": [
                            {"time": _bar_time(candles[l1], l1), "price": round(p1, 2)},
                            {"time": _bar_time(candles[l2], l2), "price": round(p2, 2)},
                        ],
                    })

    # 2. Double Top (M)
    if len(swing_highs) >= 2:
        h1, h2 = swing_highs[-2], swing_highs[-1]
        if (h2 - h1) >= 5 and (n - h2) <= 25:
            p1, p2 = float(highs[h1]), float(highs[h2])
            if abs(p1 - p2) / max(1e-6, max(p1, p2)) <= 0.03:
                neck = float(np.min(lows[h1 : h2 + 1]))
                height = max(0.01, max(p1, p2) - neck)
                if curr_c <= max(p1, p2) * 1.01:
                    conf = 0.80 if curr_c <= neck else 0.65
                    patterns.append({
                        "pattern": "DOUBLE_TOP",
                        "label": "Double Top (M)",
                        "direction": "BEARISH",
                        "confidence": conf,
                        "neckline": round(neck, 2),
                        "target": round(max(0.05, neck - height), 2),
                        "invalidation_sl": round(max(p1, p2) * 1.015, 2),
                        "points": [
                            {"time": _bar_time(candles[h1], h1), "price": round(p1, 2)},
                            {"time": _bar_time(candles[h2], h2), "price": round(p2, 2)},
                        ],
                    })

    # 3. Head & Shoulders / Inverse Head & Shoulders
    if len(swing_highs) >= 3:
        h1, h2, h3 = swing_highs[-3], swing_highs[-2], swing_highs[-1]
        if (n - h3) <= 25:
            ls, hd, rs = float(highs[h1]), float(highs[h2]), float(highs[h3])
            if hd > ls * 1.015 and hd > rs * 1.015 and abs(ls - rs) / max(1e-6, ls) <= 0.045:
                neck = float(min(np.min(lows[h1 : h2 + 1]), np.min(lows[h2 : h3 + 1])))
                height = max(0.01, hd - neck)
                patterns.append({
                    "pattern": "HEAD_AND_SHOULDERS",
                    "label": "Head & Shoulders",
                    "direction": "BEARISH",
                    "confidence": 0.78 if curr_c <= neck else 0.64,
                    "neckline": round(neck, 2),
                    "target": round(max(0.05, neck - height), 2),
                    "invalidation_sl": round(rs * 1.015, 2),
                    "points": [
                        {"time": _bar_time(candles[h1], h1), "price": round(ls, 2)},
                        {"time": _bar_time(candles[h2], h2), "price": round(hd, 2)},
                        {"time": _bar_time(candles[h3], h3), "price": round(rs, 2)},
                    ],
                })

    if len(swing_lows) >= 3:
        l1, l2, l3 = swing_lows[-3], swing_lows[-2], swing_lows[-1]
        if (n - l3) <= 25:
            ls, hd, rs = float(lows[l1]), float(lows[l2]), float(lows[l3])
            if hd < ls * 0.985 and hd < rs * 0.985 and abs(ls - rs) / max(1e-6, ls) <= 0.045:
                neck = float(max(np.max(highs[l1 : l2 + 1]), np.max(highs[l2 : l3 + 1])))
                height = max(0.01, neck - hd)
                patterns.append({
                    "pattern": "INVERSE_HEAD_AND_SHOULDERS",
                    "label": "Inverse Head & Shoulders",
                    "direction": "BULLISH",
                    "confidence": 0.78 if curr_c >= neck else 0.64,
                    "neckline": round(neck, 2),
                    "target": round(neck + height, 2),
                    "invalidation_sl": round(rs * 0.985, 2),
                    "points": [
                        {"time": _bar_time(candles[l1], l1), "price": round(ls, 2)},
                        {"time": _bar_time(candles[l2], l2), "price": round(hd, 2)},
                        {"time": _bar_time(candles[l3], l3), "price": round(rs, 2)},
                    ],
                })

    # 4. Triangles (Ascending / Descending / Symmetrical)
    if len(swing_highs) >= 2 and len(swing_lows) >= 2:
        h1, h2 = float(highs[swing_highs[-2]]), float(highs[swing_highs[-1]])
        l1, l2 = float(lows[swing_lows[-2]]), float(lows[swing_lows[-1]])
        h_flat = abs(h2 - h1) / max(1e-6, h1) <= 0.018
        l_flat = abs(l2 - l1) / max(1e-6, l1) <= 0.018
        h_falling = (h2 - h1) / max(1e-6, h1) < -0.015
        l_rising = (l2 - l1) / max(1e-6, l1) > 0.015

        if h_flat and l_rising:
            neck = max(h1, h2)
            height = max(0.01, neck - l1)
            patterns.append({
                "pattern": "ASCENDING_TRIANGLE",
                "label": "Ascending Triangle",
                "direction": "BULLISH",
                "confidence": 0.76 if curr_c >= neck else 0.68,
                "neckline": round(neck, 2),
                "target": round(neck + height * 0.85, 2),
                "invalidation_sl": round(l2 * 0.985, 2),
                "points": [],
            })
        elif l_flat and h_falling:
            neck = min(l1, l2)
            height = max(0.01, h1 - neck)
            patterns.append({
                "pattern": "DESCENDING_TRIANGLE",
                "label": "Descending Triangle",
                "direction": "BEARISH",
                "confidence": 0.76 if curr_c <= neck else 0.68,
                "neckline": round(neck, 2),
                "target": round(max(0.05, neck - height * 0.85), 2),
                "invalidation_sl": round(h2 * 1.015, 2),
                "points": [],
            })
        elif h_falling and l_rising:
            mid = (h2 + l2) / 2.0
            height = max(0.01, h1 - l1)
            bull_side = curr_c >= mid
            patterns.append({
                "pattern": "SYMMETRICAL_TRIANGLE",
                "label": "Symmetrical Triangle",
                "direction": "BULLISH" if bull_side else "BEARISH",
                "confidence": 0.62,
                "neckline": round(h2 if bull_side else l2, 2),
                "target": round((h2 + height * 0.75) if bull_side else max(0.05, l2 - height * 0.75), 2),
                "invalidation_sl": round(l2 * 0.985 if bull_side else h2 * 1.015, 2),
                "points": [],
            })

    # 5. Bull / Bear Flag (sharp 10-bar pole followed by tight 5-10 bar consolidation)
    if n >= 22:
        pole_ret = (float(closes[-8]) - float(closes[-18])) / max(1e-6, float(closes[-18])) * 100.0
        flag_hi = float(np.max(highs[-7:]))
        flag_lo = float(np.min(lows[-7:]))
        flag_range_pct = (flag_hi - flag_lo) / max(1e-6, curr_c) * 100.0
        if pole_ret >= 7.0 and flag_range_pct <= 5.5 and curr_c >= flag_lo:
            patterns.append({
                "pattern": "BULL_FLAG",
                "label": "Bull Flag Consolidation",
                "direction": "BULLISH",
                "confidence": 0.74 if curr_c >= flag_hi * 0.995 else 0.66,
                "neckline": round(flag_hi, 2),
                "target": round(flag_hi * (1.0 + min(0.18, pole_ret / 100.0)), 2),
                "invalidation_sl": round(flag_lo * 0.985, 2),
                "points": [],
            })
        elif pole_ret <= -7.0 and flag_range_pct <= 5.5 and curr_c <= flag_hi:
            patterns.append({
                "pattern": "BEAR_FLAG",
                "label": "Bear Flag Continuation",
                "direction": "BEARISH",
                "confidence": 0.74 if curr_c <= flag_lo * 1.005 else 0.66,
                "neckline": round(flag_lo, 2),
                "target": round(max(0.05, flag_lo * (1.0 - min(0.18, abs(pole_ret) / 100.0))), 2),
                "invalidation_sl": round(flag_hi * 1.015, 2),
                "points": [],
            })

    patterns.sort(key=lambda p: float(p.get("confidence", 0.0)), reverse=True)
    return patterns[:4]


def _compute_fibonacci(
    candles: List[dict], highs: np.ndarray, lows: np.ndarray, closes: np.ndarray
) -> Dict[str, Any]:
    """Compute Auto-Fibonacci retracements & extensions from active 90-bar swing."""
    n = len(closes)
    lb = min(90, n)
    sub_h = highs[-lb:]
    sub_l = lows[-lb:]
    hi_rel = int(np.argmax(sub_h))
    lo_rel = int(np.argmin(sub_l))
    sw_hi = float(sub_h[hi_rel])
    sw_lo = float(sub_l[lo_rel])
    curr_c = float(closes[-1])
    span = max(1e-6, sw_hi - sw_lo)

    # If swing low happened before swing high -> primary impulse is UP (retracement down from high)
    is_uptrend = lo_rel <= hi_rel
    if is_uptrend:
        levels = {
            "0.236": round(sw_hi - 0.236 * span, 2),
            "0.382": round(sw_hi - 0.382 * span, 2),
            "0.500": round(sw_hi - 0.500 * span, 2),
            "0.618": round(sw_hi - 0.618 * span, 2),
            "0.786": round(sw_hi - 0.786 * span, 2),
            "1.272_ext": round(sw_hi + 0.272 * span, 2),
            "1.618_ext": round(sw_hi + 0.618 * span, 2),
        }
        in_golden_pocket = levels["0.618"] * 0.99 <= curr_c <= levels["0.500"] * 1.01
    else:
        levels = {
            "0.236": round(sw_lo + 0.236 * span, 2),
            "0.382": round(sw_lo + 0.382 * span, 2),
            "0.500": round(sw_lo + 0.500 * span, 2),
            "0.618": round(sw_lo + 0.618 * span, 2),
            "0.786": round(sw_lo + 0.786 * span, 2),
            "1.272_ext": round(max(0.05, sw_lo - 0.272 * span), 2),
            "1.618_ext": round(max(0.05, sw_lo - 0.618 * span), 2),
        }
        in_golden_pocket = levels["0.500"] * 0.99 <= curr_c <= levels["0.618"] * 1.01

    return {
        "impulse_direction": "UP" if is_uptrend else "DOWN",
        "swing_high": round(sw_hi, 2),
        "swing_low": round(sw_lo, 2),
        "swing_high_time": _bar_time(candles[n - lb + hi_rel], n - lb + hi_rel),
        "swing_low_time": _bar_time(candles[n - lb + lo_rel], n - lb + lo_rel),
        "levels": levels,
        "in_golden_pocket": bool(in_golden_pocket),
    }


def _detect_divergences(
    candles: List[dict],
    closes: np.ndarray,
    highs: np.ndarray,
    lows: np.ndarray,
    swing_highs: List[int],
    swing_lows: List[int],
) -> List[Dict[str, Any]]:
    """Detect RSI (14) and MACD Histogram regular bullish & bearish divergences."""
    divs: List[Dict[str, Any]] = []
    n = len(closes)
    if n < 35:
        return divs

    s_close = pd.Series(closes, dtype=float)
    delta = s_close.diff()
    gain = delta.clip(lower=0.0).ewm(alpha=1.0 / 14.0, adjust=False).mean()
    loss = (-delta.clip(upper=0.0)).ewm(alpha=1.0 / 14.0, adjust=False).mean()
    rs = gain / loss.replace(0.0, np.nan)
    rsi = (100.0 - (100.0 / (1.0 + rs))).fillna(50.0).to_numpy()

    ema12 = s_close.ewm(span=12, adjust=False).mean()
    ema26 = s_close.ewm(span=26, adjust=False).mean()
    macd_line = ema12 - ema26
    macd_hist = (macd_line - macd_line.ewm(span=9, adjust=False).mean()).to_numpy()

    if len(swing_lows) >= 2:
        l1, l2 = swing_lows[-2], swing_lows[-1]
        if (n - l2) <= 20 and l1 >= 20:
            if lows[l2] < lows[l1] * 0.995 and rsi[l2] > rsi[l1] + 2.5:
                divs.append({
                    "type": "BULLISH_RSI_DIVERGENCE",
                    "direction": "BULLISH",
                    "indicator": "RSI(14)",
                    "detail": f"Price lower low ({lows[l2]:.2f} < {lows[l1]:.2f}) while RSI made higher low ({rsi[l2]:.1f} > {rsi[l1]:.1f})",
                    "start_time": _bar_time(candles[l1], l1),
                    "start_price": round(float(lows[l1]), 2),
                    "end_time": _bar_time(candles[l2], l2),
                    "end_price": round(float(lows[l2]), 2),
                })
            if lows[l2] < lows[l1] * 0.995 and macd_hist[l2] > macd_hist[l1]:
                divs.append({
                    "type": "BULLISH_MACD_DIVERGENCE",
                    "direction": "BULLISH",
                    "indicator": "MACD_HIST",
                    "detail": f"Price lower low ({lows[l2]:.2f}) with rising MACD momentum",
                    "start_time": _bar_time(candles[l1], l1),
                    "start_price": round(float(lows[l1]), 2),
                    "end_time": _bar_time(candles[l2], l2),
                    "end_price": round(float(lows[l2]), 2),
                })

    if len(swing_highs) >= 2:
        h1, h2 = swing_highs[-2], swing_highs[-1]
        if (n - h2) <= 20 and h1 >= 20:
            if highs[h2] > highs[h1] * 1.005 and rsi[h2] < rsi[h1] - 2.5:
                divs.append({
                    "type": "BEARISH_RSI_DIVERGENCE",
                    "direction": "BEARISH",
                    "indicator": "RSI(14)",
                    "detail": f"Price higher high ({highs[h2]:.2f} > {highs[h1]:.2f}) while RSI made lower high ({rsi[h2]:.1f} < {rsi[h1]:.1f})",
                    "start_time": _bar_time(candles[h1], h1),
                    "start_price": round(float(highs[h1]), 2),
                    "end_time": _bar_time(candles[h2], h2),
                    "end_price": round(float(highs[h2]), 2),
                })
            if highs[h2] > highs[h1] * 1.005 and macd_hist[h2] < macd_hist[h1]:
                divs.append({
                    "type": "BEARISH_MACD_DIVERGENCE",
                    "direction": "BEARISH",
                    "indicator": "MACD_HIST",
                    "detail": f"Price higher high ({highs[h2]:.2f}) with fading MACD momentum",
                    "start_time": _bar_time(candles[h1], h1),
                    "start_price": round(float(highs[h1]), 2),
                    "end_time": _bar_time(candles[h2], h2),
                    "end_price": round(float(highs[h2]), 2),
                })

    return divs


def compute_chartist_analysis(
    candles: List[dict],
    indicators: Optional[Dict[str, Any]] = None,
    events: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Master Automated Pro Chartist analyzer.
    Returns trendlines, parallel channels, chart patterns, Fibonacci levels,
    divergences, pro indicators, candlestick patterns, and Swing/Options biases.
    """
    if not candles or len(candles) < 30:
        return {
            "available": False,
            "reason": "Insufficient bars (< 30) for structural chartist analysis.",
            "trendlines": [],
            "channel": None,
            "chart_patterns": [],
            "fibonacci": None,
            "divergences": [],
            "candlestick_patterns": [],
            "pro_indicators": {},
            "chartist_score_delta": 0.0,
            "chartist_veto_reason": None,
            "swing_bias": "NEUTRAL",
            "options_bias": "NEUTRAL",
            "buy_zone": None,
            "sell_zone": None,
        }

    df = candles_to_df(candles)
    highs = (df["High"] if "High" in df.columns else df["high"]).to_numpy(dtype=float)
    lows = (df["Low"] if "Low" in df.columns else df["low"]).to_numpy(dtype=float)
    closes = (df["Close"] if "Close" in df.columns else df["close"]).to_numpy(dtype=float)
    n = len(closes)
    curr_c = float(closes[-1])

    swing_highs, swing_lows = _find_swing_pivots(highs, lows, order=4)
    trendlines: List[Dict[str, Any]] = []
    res_tl = _fit_trendline(swing_highs, highs, candles, is_upper=True)
    sup_tl = _fit_trendline(swing_lows, lows, candles, is_upper=False)
    if res_tl:
        trendlines.append(res_tl)
    if sup_tl:
        trendlines.append(sup_tl)

    channel = _compute_channel(candles, closes, highs, lows, lookback=60)
    chart_patterns = _detect_chart_patterns(candles, highs, lows, closes, swing_highs, swing_lows)
    fibonacci = _compute_fibonacci(candles, highs, lows, closes)
    divergences = _detect_divergences(candles, closes, highs, lows, swing_highs, swing_lows)

    # Reuse AdvancedIndicators for Ichimoku, Squeeze, Pivots, Candlesticks + Donchian/NR7
    ichimoku = AdvancedIndicators.compute_ichimoku(df)
    squeeze = AdvancedIndicators.compute_volatility_squeeze(df)
    pivots = AdvancedIndicators.compute_pivot_levels(df)
    candlesticks = AdvancedIndicators.detect_candlestick_patterns(df)

    donchian_20_hi = float(np.max(highs[-21:-1])) if n >= 21 else float(np.max(highs))
    donchian_20_lo = float(np.min(lows[-21:-1])) if n >= 21 else float(np.min(lows))
    donchian_signal = (
        "DONCHIAN_20_BREAKOUT_UP" if curr_c > donchian_20_hi
        else ("DONCHIAN_20_BREAKDOWN" if curr_c < donchian_20_lo else "INSIDE_DONCHIAN_20")
    )
    ranges = highs - lows
    nr7_inside = bool(
        n >= 7
        and ranges[-1] <= float(np.min(ranges[-7:])) * 1.01
        and highs[-1] <= highs[-2]
        and lows[-1] >= lows[-2]
    )

    # Compute Swing & Options Confluence Delta (-10 .. +10) & Structural Veto
    delta = 0.0
    veto_reason: Optional[str] = None
    ch_status = str(channel.get("status") or "")
    if ch_status == "BREAKOUT_ABOVE_CHANNEL":
        delta += 4.5
    elif ch_status == "NEAR_CHANNEL_SUPPORT" and channel.get("direction") != "DESCENDING":
        delta += 3.0
    elif ch_status == "NEAR_CHANNEL_RESISTANCE" and channel.get("direction") == "DESCENDING":
        delta -= 4.0
        veto_reason = f"Chartist Veto: Price at Descending Channel Resistance (₹{channel['upper_now']:.2f}, {channel['channel_position_pct']:.0f}% of channel)."
    elif ch_status == "BREAKDOWN_BELOW_CHANNEL":
        delta -= 5.0
        veto_reason = f"Chartist Veto: Channel Breakdown below ₹{channel['lower_now']:.2f}."

    if fibonacci.get("in_golden_pocket") and fibonacci.get("impulse_direction") == "UP":
        delta += 2.5

    for pat in chart_patterns[:2]:
        if pat["direction"] == "BULLISH":
            delta += 3.0 * float(pat.get("confidence", 0.6))
        else:
            delta -= 3.5 * float(pat.get("confidence", 0.6))
            if veto_reason is None and float(pat.get("confidence", 0.0)) >= 0.72:
                veto_reason = f"Chartist Bearish Pattern ({pat['label']}, target ₹{pat['target']:.2f})."

    for dv in divergences[:2]:
        if dv["direction"] == "BULLISH":
            delta += 2.5
        else:
            delta -= 3.0
            if veto_reason is None and dv["indicator"] == "RSI(14)":
                veto_reason = f"Chartist Bearish RSI Divergence ({dv['detail']})."

    if ichimoku.get("signal") == "BULLISH":
        delta += 1.5
    elif ichimoku.get("signal") == "BEARISH":
        delta -= 1.5

    delta = round(float(np.clip(delta, -10.0, 10.0)), 2)

    if delta >= 3.0 and veto_reason is None:
        swing_bias = "BULLISH_STRUCTURE"
    elif delta <= -3.0 or veto_reason is not None:
        swing_bias = "BEARISH_STRUCTURE"
    else:
        swing_bias = "NEUTRAL_STRUCTURE"

    # Options (Calls / Puts) Structural Guidance
    if squeeze.get("squeeze_on"):
        options_bias = "SQUEEZE_STRADDLE_OR_BREAKOUT"
    elif swing_bias == "BULLISH_STRUCTURE":
        options_bias = "BULLISH_CALL_CE_BIAS"
    elif swing_bias == "BEARISH_STRUCTURE":
        options_bias = "BEARISH_PUT_PE_BIAS"
    else:
        options_bias = "RANGE_BOUND_SPREAD_OR_CONDOR"

    # Explicit Buying Zone (Demand / Support / Golden Pocket) & Selling Zone (Supply / Resistance / Target)
    atr_est = float(np.mean(ranges[-14:])) if n >= 14 else max(curr_c * 0.015, float(np.mean(ranges)))
    atr_est = max(atr_est, curr_c * 0.005)
    sup_anchors: List[float] = []
    res_anchors: List[float] = []
    for tl in trendlines:
        if tl["kind"] == "SUPPORT_TRENDLINE" and 0.90 * curr_c <= tl["end_price"] <= curr_c * 1.02:
            sup_anchors.append(float(tl["end_price"]))
        elif tl["kind"] == "RESISTANCE_TRENDLINE" and curr_c * 0.98 <= tl["end_price"] <= curr_c * 1.25:
            res_anchors.append(float(tl["end_price"]))
    if channel:
        if 0.90 * curr_c <= float(channel["lower_now"]) <= curr_c * 1.02:
            sup_anchors.append(float(channel["lower_now"]))
        if curr_c * 0.98 <= float(channel["upper_now"]) <= curr_c * 1.25:
            res_anchors.append(float(channel["upper_now"]))
    fib_lvls = (fibonacci or {}).get("levels") or {}
    if fibonacci and fibonacci.get("impulse_direction") == "UP":
        for fk in ("0.382", "0.500", "0.618"):
            fv = fib_lvls.get(fk)
            if fv and 0.90 * curr_c <= float(fv) <= curr_c * 1.02:
                sup_anchors.append(float(fv))
        ext_fv = fib_lvls.get("1.272_ext")
        if ext_fv and curr_c * 1.01 < float(ext_fv) <= curr_c * 1.30:
            res_anchors.append(float(ext_fv))
    for pat in chart_patterns[:2]:
        if pat.get("direction") == "BULLISH" and float(pat.get("target", 0)) > curr_c * 1.01:
            res_anchors.append(float(pat["target"]))
        elif pat.get("direction") == "BEARISH" and float(pat.get("target", 0)) < curr_c * 0.99:
            sup_anchors.append(float(pat["target"]))

    buy_mid = float(np.median(sup_anchors)) if sup_anchors else max(0.05, curr_c - 1.1 * atr_est)
    buy_half = max(0.35 * atr_est, buy_mid * 0.006)
    buy_low = max(0.05, round(buy_mid - buy_half, 2))
    buy_high = round(buy_mid + buy_half, 2)
    buy_sl = max(0.05, round(buy_low - 0.85 * atr_est, 2))

    sell_mid = float(np.median(res_anchors)) if res_anchors else round(curr_c + 2.0 * atr_est, 2)
    if sell_mid <= buy_high * 1.015:
        sell_mid = round(max(curr_c, buy_high) + 1.8 * atr_est, 2)
    sell_half = max(0.35 * atr_est, sell_mid * 0.006)
    sell_low = round(sell_mid - sell_half, 2)
    sell_high = round(sell_mid + sell_half, 2)

    if buy_low <= curr_c <= buy_high:
        bz_signal = "BUY_ZONE_ACTIVE"
    elif curr_c > buy_high:
        bz_signal = "WAIT_PULLBACK_TO_BUY_ZONE"
    else:
        bz_signal = "BELOW_BUY_ZONE_SUPPORT"

    if sell_low <= curr_c <= sell_high:
        sz_signal = "SELL_ZONE_ACTIVE"
    elif curr_c > sell_high:
        sz_signal = "ABOVE_SELL_ZONE_BREAKOUT"
    else:
        sz_signal = "UPSIDE_TO_SELL_ZONE"

    buy_zone = {
        "low": buy_low,
        "high": buy_high,
        "mid": round((buy_low + buy_high) / 2.0, 2),
        "stop_loss": buy_sl,
        "in_zone_now": bool(buy_low <= curr_c <= buy_high),
        "signal_now": bz_signal,
        "start_time": _bar_time(candles[max(0, n - 15)], max(0, n - 15)),
        "end_time": _bar_time(candles[-1], n - 1),
    }
    sell_zone = {
        "low": sell_low,
        "high": sell_high,
        "mid": round((sell_low + sell_high) / 2.0, 2),
        "in_zone_now": bool(sell_low <= curr_c <= sell_high),
        "signal_now": sz_signal,
        "start_time": _bar_time(candles[max(0, n - 15)], max(0, n - 15)),
        "end_time": _bar_time(candles[-1], n - 1),
    }

    return {
        "available": True,
        "trendlines": trendlines,
        "channel": channel,
        "chart_patterns": chart_patterns,
        "fibonacci": fibonacci,
        "divergences": divergences,
        "candlestick_patterns": candlesticks[:8],
        "pro_indicators": {
            "ichimoku": ichimoku,
            "squeeze": squeeze,
            "pivots": pivots,
            "donchian_20_high": round(donchian_20_hi, 2),
            "donchian_20_low": round(donchian_20_lo, 2),
            "donchian_signal": donchian_signal,
            "nr7_inside_bar": nr7_inside,
        },
        "events": events or {},
        "chartist_score_delta": delta,
        "chartist_veto_reason": veto_reason,
        "swing_bias": swing_bias,
        "options_bias": options_bias,
        "buy_zone": buy_zone,
        "sell_zone": sell_zone,
    }


__all__ = ["compute_chartist_analysis"]
