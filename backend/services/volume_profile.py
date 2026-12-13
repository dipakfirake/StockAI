"""
Volume Profile calculation service.

Computes the distribution of traded volume across price bins to identify
institutional accumulation/distribution zones:
  - Point of Control (POC): price level with highest traded volume
  - Value Area High (VAH): upper bound of 70% volume concentration
  - Value Area Low (VAL): lower bound of 70% volume concentration
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from backend.core.logging_config import get_logger

logger = get_logger(__name__)


def calculate_volume_profile(
    df: pd.DataFrame,
    num_bins: int = 50,
    value_area_pct: float = 0.70,
) -> dict:
    """
    Compute institutional Volume Profile (`U-188`, `U-190`) from OHLCV DataFrame:
      - Exact Volume-Delta Buy/Sell bar apportionment (`(C - L)/(H - L)`) preserving total volume
      - Point of Control (POC), Value Area High/Low (70% around POC)
      - High Volume Nodes (HVN), Low Volume Nodes (LVN / fast-travel zones)
      - Rolling 5D / 20D Value Area summaries & Naked POCs (untested prior session POCs)
    """
    if df.empty or len(df) < 5:
        logger.warning("Insufficient data for volume profile (need >= 5 rows)")
        return {"bins": [], "poc": 0, "vah": 0, "val": 0, "total_volume": 0, "hvn_levels": [], "lvn_levels": [], "naked_pocs": [], "rolling_profiles": {}}

    period_high = float(df["High"].max())
    period_low = float(df["Low"].min())

    if period_high == period_low:
        return {"bins": [], "poc": period_high, "vah": period_high, "val": period_low, "total_volume": 0, "hvn_levels": [], "lvn_levels": [], "naked_pocs": [], "rolling_profiles": {}}

    bin_edges = np.linspace(period_low, period_high, num_bins + 1)
    bin_mids = (bin_edges[:-1] + bin_edges[1:]) / 2.0

    buy_volumes = np.zeros(num_bins)
    sell_volumes = np.zeros(num_bins)

    closes = df["Close"].values
    opens = df["Open"].values
    highs = df["High"].values
    lows = df["Low"].values
    volumes = df["Volume"].values

    for i in range(len(df)):
        candle_low = float(lows[i])
        candle_high = float(highs[i])
        vol = float(volumes[i])
        rng = candle_high - candle_low
        # Proportional close-location volume delta (`U-190`) vs binary open-close
        if rng > 1e-6:
            buy_frac = max(0.15, min(0.85, (float(closes[i]) - candle_low) / rng))
        else:
            buy_frac = 1.0 if float(closes[i]) > float(opens[i]) else 0.0

        bin_start = int(np.searchsorted(bin_edges, candle_low, side="right")) - 1
        bin_end = int(np.searchsorted(bin_edges, candle_high, side="left"))

        bin_start = max(0, bin_start)
        bin_end = min(num_bins - 1, bin_end)

        num_overlapping = bin_end - bin_start + 1
        if num_overlapping <= 0:
            continue

        vol_per_bin = vol / num_overlapping
        buy_part = vol_per_bin * buy_frac
        sell_part = vol_per_bin * (1.0 - buy_frac)

        for b in range(bin_start, bin_end + 1):
            buy_volumes[b] += buy_part
            sell_volumes[b] += sell_part

    total_volumes = buy_volumes + sell_volumes
    grand_total = float(total_volumes.sum())

    # Point of Control — price level with the highest total volume
    poc_idx = int(np.argmax(total_volumes))
    poc_price = float(bin_mids[poc_idx])

    # Value Area — contiguous range around POC containing value_area_pct (default 70%)
    target_volume = grand_total * value_area_pct
    accumulated = float(total_volumes[poc_idx])
    va_low_idx = poc_idx
    va_high_idx = poc_idx

    while accumulated < target_volume and (va_low_idx > 0 or va_high_idx < num_bins - 1):
        expand_low = total_volumes[va_low_idx - 1] if va_low_idx > 0 else 0
        expand_high = total_volumes[va_high_idx + 1] if va_high_idx < num_bins - 1 else 0

        if expand_low >= expand_high and va_low_idx > 0:
            va_low_idx -= 1
            accumulated += total_volumes[va_low_idx]
        elif va_high_idx < num_bins - 1:
            va_high_idx += 1
            accumulated += total_volumes[va_high_idx]
        elif va_low_idx > 0:
            va_low_idx -= 1
            accumulated += total_volumes[va_low_idx]
        else:
            break

    vah = float(bin_edges[va_high_idx + 1])
    val = float(bin_edges[va_low_idx])

    # Identify High Volume Nodes (HVN) and Low Volume Nodes (LVN fast-travel pockets) (`U-188`)
    mean_v = float(np.mean(total_volumes)) if num_bins > 0 else 0.0
    hvn_levels = [round(float(bin_mids[b]), 2) for b in range(num_bins) if mean_v > 0 and total_volumes[b] >= mean_v * 1.45][:6]
    lvn_levels = [round(float(bin_mids[b]), 2) for b in range(1, num_bins - 1) if mean_v > 0 and 0 < total_volumes[b] <= mean_v * 0.45][:6]

    bins = []
    for b in range(num_bins):
        bv = round(float(buy_volumes[b]), 0)
        sv = round(float(sell_volumes[b]), 0)
        tv = round(bv + sv, 0)
        bins.append({
            "price_low": round(float(bin_edges[b]), 2),
            "price_high": round(float(bin_edges[b + 1]), 2),
            "price_mid": round(float(bin_mids[b]), 2),
            "price_level": round(float(bin_mids[b]), 2),
            "buy_volume": bv,
            "sell_volume": sv,
            "delta_volume": round(bv - sv, 0),
            "total_volume": tv,
        })

    bin_total = sum(b["total_volume"] for b in bins)

    # Naked POC (nPOC) & Rolling 5D / 20D sub-profiles (`U-188`)
    naked_pocs: list[float] = []
    rolling_profiles: dict[str, dict] = {}
    if len(df) >= 20:
        for w_name, win in (("rolling_5d", 5), ("rolling_20d", 20)):
            sub_df = df.iloc[-win:]
            sh, sl = float(sub_df["High"].max()), float(sub_df["Low"].min())
            if sh > sl:
                sub_edges = np.linspace(sl, sh, 17)
                sub_mids = (sub_edges[:-1] + sub_edges[1:]) / 2.0
                hist, _ = np.histogram(sub_df["Close"].to_numpy(dtype=float), bins=sub_edges, weights=np.maximum(1.0, sub_df["Volume"].to_numpy(dtype=float)))
                sp_idx = int(np.argmax(hist))
                rolling_profiles[w_name] = {"poc": round(float(sub_mids[sp_idx]), 2), "high": round(sh, 2), "low": round(sl, 2)}
        # Check prior 20-bar chunk POC against recent price range (naked if untested)
        if len(df) >= 40:
            prior = df.iloc[-40:-20]
            ph, pl = float(prior["High"].max()), float(prior["Low"].min())
            if ph > pl:
                pe, _ = np.histogram(prior["Close"].to_numpy(dtype=float), bins=16, range=(pl, ph), weights=np.maximum(1.0, prior["Volume"].to_numpy(dtype=float)))
                p_edges = np.linspace(pl, ph, 17)
                prior_poc = float((p_edges[int(np.argmax(pe))] + p_edges[int(np.argmax(pe)) + 1]) * 0.5)
                recent_lo = float(df["Low"].iloc[-15:].min())
                recent_hi = float(df["High"].iloc[-15:].max())
                if not (recent_lo <= prior_poc <= recent_hi):
                    naked_pocs.append(round(prior_poc, 2))

    return {
        "bins": bins,
        "poc": round(poc_price, 2),
        "poc_price": round(poc_price, 2),
        "vah": round(vah, 2),
        "val": round(val, 2),
        "total_volume": bin_total,
        "hvn_levels": hvn_levels,
        "lvn_levels": lvn_levels,
        "naked_pocs": naked_pocs,
        "rolling_profiles": rolling_profiles,
    }
