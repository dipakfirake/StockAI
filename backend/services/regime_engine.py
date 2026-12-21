"""
Phase 1 Quantitative Market Regime, Full-Universe Breadth, 11-Sector RRG & Macro Overlay (`U-029`..`U-050`).

Designed with zero circular imports and zero N+1 Fyers/scraper bursts:
  - Breadth / RRG / Correlation math runs purely in vectorized NumPy over locally prefetched
    Bhavcopy DB daily candles or pre-fetched index series.
  - Global Macro (S&P/Nasdaq, Crude CL=F, USD/INR INR=X, 10Y ^TNX) uses a single 15-min Redis cache
    with strict bounded timeouts (<= 2.5s).
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional

import numpy as np

from backend.core.cache import cache_get, cache_set
from backend.core.executors import run_in_scraper_executor
from backend.core.logging_config import get_logger

logger = get_logger(__name__)

# Complete 11-Sector NSE Universe (U-034)
ALL_SECTOR_INDICES: List[Dict[str, str]] = [
    {"name": "Nifty Bank", "symbol": "^NSEBANK", "screener_sector": "Banking & Financials"},
    {"name": "Nifty IT", "symbol": "^CNXIT", "screener_sector": "IT & Technology"},
    {"name": "Nifty Auto", "symbol": "^CNXAUTO", "screener_sector": "Auto & EV"},
    {"name": "Nifty Pharma", "symbol": "^CNXPHARMA", "screener_sector": "Pharma & Healthcare"},
    {"name": "Nifty Metal", "symbol": "^CNXMETAL", "screener_sector": "Metals & Mining"},
    {"name": "Nifty Energy", "symbol": "^CNXENERGY", "screener_sector": "Energy & Power"},
    {"name": "Nifty FMCG", "symbol": "^CNXFMCG", "screener_sector": "FMCG & Consumer"},
    {"name": "Nifty Realty", "symbol": "^CNXREALTY", "screener_sector": "Realty & Infrastructure"},
    {"name": "Nifty PSU Bank", "symbol": "^CNXPSUBANK", "screener_sector": "Banking & Financials"},
    {"name": "Nifty Media", "symbol": "^CNXMEDIA", "screener_sector": "Media & Telecom"},
    {"name": "Nifty CPSE", "symbol": "^CNXCPSE", "screener_sector": "PSU & Defence"},
]

SCREENER_TO_SECTOR_INDEX: Dict[str, str] = {
    "Banking & Financials": "^NSEBANK",
    "BANKING": "^NSEBANK",
    "IT & Technology": "^CNXIT",
    "IT": "^CNXIT",
    "Auto & EV": "^CNXAUTO",
    "Automotive & Ancillaries": "^CNXAUTO",
    "AUTO": "^CNXAUTO",
    "Pharma & Healthcare": "^CNXPHARMA",
    "PHARMA": "^CNXPHARMA",
    "Metals & Mining": "^CNXMETAL",
    "METAL": "^CNXMETAL",
    "Energy & Power": "^CNXENERGY",
    "Energy & Utilities": "^CNXENERGY",
    "ENERGY": "^CNXENERGY",
    "FMCG & Consumer": "^CNXFMCG",
    "FMCG": "^CNXFMCG",
    "Realty & Infrastructure": "^CNXREALTY",
    "REALTY": "^CNXREALTY",
}


def _ema_array(arr: np.ndarray, span: int) -> np.ndarray:
    if len(arr) == 0:
        return np.array([], dtype=np.float64)
    alpha = 2.0 / (span + 1.0)
    out = np.empty_like(arr, dtype=np.float64)
    out[0] = float(arr[0])
    one_m = 1.0 - alpha
    for i in range(1, len(arr)):
        out[i] = alpha * float(arr[i]) + one_m * out[i - 1]
    return out


def compute_distribution_days(benchmark_bars: Optional[List[dict]], window: int = 25) -> int:
    """Count NSE benchmark distribution days (`close <= -0.25%` on higher volume over rolling `window` days, `U-043`)."""
    if not benchmark_bars or len(benchmark_bars) < 3:
        return 0
    slice_bars = benchmark_bars[-(window + 1) :]
    dist_cnt = 0
    for i in range(1, len(slice_bars)):
        prev_c = float(slice_bars[i - 1].get("close") or 0.0)
        cur_c = float(slice_bars[i].get("close") or 0.0)
        prev_v = float(slice_bars[i - 1].get("volume") or 0.0)
        cur_v = float(slice_bars[i].get("volume") or 0.0)
        if prev_c > 0 and cur_c > 0:
            chg_pct = (cur_c - prev_c) / prev_c
            if chg_pct <= -0.0025 and (cur_v > prev_v or (prev_v == 0 and chg_pct <= -0.008)):
                dist_cnt += 1
    return dist_cnt


def compute_full_universe_breadth(
    bars_by_symbol: Dict[str, List[dict]],
    benchmark_bars: Optional[List[dict]] = None,
    midcap_bars: Optional[List[dict]] = None,
) -> Dict[str, Any]:
    """
    Compute genuine market internals strictly in NumPy with 0 external HTTP calls (`U-029`, `U-030`,
    `U-031`, `U-041`, `U-042`, `U-043`).
    """
    advances = 0
    declines = 0
    unchanged = 0
    above_20 = 0
    above_50 = 0
    above_200 = 0
    eligible_20 = 0
    eligible_50 = 0
    eligible_200 = 0
    new_52w_highs = 0
    new_52w_lows = 0
    high_low_universe = 0

    daily_net_history: List[int] = []
    ret_vectors: List[np.ndarray] = []

    valid_series: List[np.ndarray] = []
    for sym, bars in (bars_by_symbol or {}).items():
        if not bars or len(bars) < 2:
            continue
        closes = np.fromiter((float(b.get("close") or 0.0) for b in bars), dtype=np.float64, count=len(bars))
        closes = closes[closes > 0]
        if len(closes) < 2:
            continue
        valid_series.append(closes)
        last_c = float(closes[-1])
        prev_c = float(closes[-2])
        if last_c > prev_c * 1.0005:
            advances += 1
        elif last_c < prev_c * 0.9995:
            declines += 1
        else:
            unchanged += 1

        if len(closes) >= 20:
            eligible_20 += 1
            if last_c > float(_ema_array(closes, 20)[-1]):
                above_20 += 1
        if len(closes) >= 50:
            eligible_50 += 1
            if last_c > float(_ema_array(closes, 50)[-1]):
                above_50 += 1
        if len(closes) >= 200:
            eligible_200 += 1
            if last_c > float(_ema_array(closes, 200)[-1]):
                above_200 += 1

        if len(closes) >= 60:
            win_hi = closes[-min(252, len(closes)) :]
            hi_52 = float(np.max(win_hi[:-1])) if len(win_hi) > 1 else last_c
            lo_52 = float(np.min(win_hi[:-1])) if len(win_hi) > 1 else last_c
            high_low_universe += 1
            if last_c >= hi_52 * 0.995:
                new_52w_highs += 1
            elif last_c <= lo_52 * 1.005:
                new_52w_lows += 1

        if len(closes) >= 22 and len(ret_vectors) < 30:
            rets = np.diff(closes[-22:]) / np.where(closes[-22:-1] > 0, closes[-22:-1], 1.0)
            if len(rets) == 21 and np.std(rets) > 1e-8:
                ret_vectors.append(rets[-20:])

    # Historical net advances for 19/39-EMA McClellan Oscillator (tail 60 sessions)
    min_hist_len = min((len(c) for c in valid_series), default=0)
    tail_n = min(60, min_hist_len - 1) if min_hist_len >= 2 else 0
    if tail_n >= 5:
        for offset in range(tail_n, 0, -1):
            a_cnt = 0
            d_cnt = 0
            for c_arr in valid_series:
                c_now = c_arr[-offset]
                c_prev = c_arr[-(offset + 1)]
                if c_now > c_prev * 1.0005:
                    a_cnt += 1
                elif c_now < c_prev * 0.9995:
                    d_cnt += 1
            daily_net_history.append(a_cnt - d_cnt)
    else:
        daily_net_history.append(advances - declines)

    net_arr = np.array(daily_net_history, dtype=np.float64)
    ema19 = float(_ema_array(net_arr, 19)[-1]) if len(net_arr) else 0.0
    ema39 = float(_ema_array(net_arr, 39)[-1]) if len(net_arr) else 0.0
    mcclellan_osc = round(ema19 - ema39, 2)

    pairwise_corr = 0.0
    if len(ret_vectors) >= 5:
        mat = np.vstack(ret_vectors)
        corr_mat = np.corrcoef(mat)
        n_m = corr_mat.shape[0]
        if n_m > 1:
            triu_vals = corr_mat[np.triu_indices(n_m, k=1)]
            triu_vals = triu_vals[np.isfinite(triu_vals)]
            if len(triu_vals) > 0:
                pairwise_corr = round(float(np.mean(triu_vals)), 3)

    mid_small_bullish: Optional[bool] = None
    mid_nifty_ratio: Optional[float] = None
    if benchmark_bars and midcap_bars and len(benchmark_bars) >= 22 and len(midcap_bars) >= 22:
        k_len = min(len(benchmark_bars), len(midcap_bars), 60)
        b_cls = np.array([float(b.get("close") or 0.0) for b in benchmark_bars[-k_len:]], dtype=np.float64)
        m_cls = np.array([float(b.get("close") or 0.0) for b in midcap_bars[-k_len:]], dtype=np.float64)
        mask = (b_cls > 0) & (m_cls > 0)
        if int(np.sum(mask)) >= 20:
            ratio_arr = m_cls[mask] / b_cls[mask]
            ratio_ema20 = float(_ema_array(ratio_arr, 20)[-1])
            mid_nifty_ratio = round(float(ratio_arr[-1]), 4)
            mid_small_bullish = bool(ratio_arr[-1] >= ratio_ema20)

    ad_ratio = round(advances / max(1, declines), 2)
    pct_20 = round((above_20 / eligible_20) * 100.0, 1) if eligible_20 >= 3 else None
    pct_50 = round((above_50 / eligible_50) * 100.0, 1) if eligible_50 >= 3 else None
    pct_200 = round((above_200 / eligible_200) * 100.0, 1) if eligible_200 >= 3 else None
    dist_days = compute_distribution_days(benchmark_bars, window=25)

    hindenburg_warning = bool(
        high_low_universe >= 15
        and (new_52w_highs / high_low_universe) >= 0.022
        and (new_52w_lows / high_low_universe) >= 0.022
    )

    return {
        "sample_size": len(valid_series),
        "advances": advances,
        "declines": declines,
        "unchanged": unchanged,
        "ad_ratio": ad_ratio,
        "ad_net": advances - declines,
        "mcclellan_oscillator": mcclellan_osc,
        "mcclellan_ema19": round(ema19, 2),
        "mcclellan_ema39": round(ema39, 2),
        "pct_above_20ema": pct_20,
        "pct_above_50ema": pct_50,
        "pct_above_200ema": pct_200,
        "new_52w_highs": new_52w_highs,
        "new_52w_lows": new_52w_lows,
        "net_52w_high_low": new_52w_highs - new_52w_lows,
        "hindenburg_warning": hindenburg_warning,
        "distribution_days_25d": dist_days,
        "pairwise_corr_20d": pairwise_corr,
        "macro_beta_lock": pairwise_corr > 0.55,
        "midcap_nifty_ratio": mid_nifty_ratio,
        "mid_small_leadership_bullish": mid_small_bullish,
    }


def compute_sector_rrg(
    sector_bars_map: Dict[str, List[dict]],
    benchmark_bars: List[dict],
) -> Dict[str, Dict[str, Any]]:
    """
    Compute JdK-style Relative Rotation Graph (`RS_Ratio`, `RS_Momentum`, Quadrant)
    against `^NSEI` for all tracked sector indices (`U-034`, `U-035`).
    """
    out: Dict[str, Dict[str, Any]] = {}
    if not benchmark_bars or len(benchmark_bars) < 25:
        return out

    b_closes = np.array([float(b.get("close") or 0.0) for b in benchmark_bars], dtype=np.float64)
    b_closes = b_closes[b_closes > 0]
    if len(b_closes) < 25:
        return out

    meta_by_sym = {s["symbol"]: s for s in ALL_SECTOR_INDICES}
    for sym, bars in (sector_bars_map or {}).items():
        if not bars or len(bars) < 25:
            continue
        s_closes = np.array([float(b.get("close") or 0.0) for b in bars], dtype=np.float64)
        s_closes = s_closes[s_closes > 0]
        k = min(len(s_closes), len(b_closes), 130)
        if k < 25:
            continue
        s_arr = s_closes[-k:]
        b_arr = b_closes[-k:]
        rs = (s_arr / b_arr) * 100.0
        rs_ma = _ema_array(rs, 20)
        # Normalized RS ratio centered cleanly at 100.0
        rs_norm_series = 100.0 + ((rs - rs_ma) / np.where(rs_ma > 0, rs_ma, 1.0)) * 400.0
        rs_ratio = round(float(rs_norm_series[-1]), 2)
        rs_ratio_5d_ago = float(rs_norm_series[-6]) if len(rs_norm_series) >= 6 else float(rs_norm_series[0])
        rs_momentum = round(100.0 + (rs_ratio - rs_ratio_5d_ago) * 1.5, 2)

        ema20 = float(_ema_array(s_arr, 20)[-1])
        above_ema20 = bool(s_arr[-1] > ema20)
        ret_5d = round(((s_arr[-1] / s_arr[-6]) - 1.0) * 100.0, 2) if len(s_arr) >= 6 else 0.0
        ret_20d = round(((s_arr[-1] / s_arr[-21]) - 1.0) * 100.0, 2) if len(s_arr) >= 21 else 0.0

        if rs_ratio >= 100.0 and rs_momentum >= 100.0:
            quadrant = "LEADING"
        elif rs_ratio >= 100.0 and rs_momentum < 100.0:
            quadrant = "WEAKENING"
        elif rs_ratio < 100.0 and rs_momentum >= 100.0:
            quadrant = "IMPROVING"
        else:
            quadrant = "LAGGING"

        gate_pass = bool(above_ema20 or quadrant in ("LEADING", "IMPROVING"))
        meta = meta_by_sym.get(sym, {"name": sym, "screener_sector": ""})
        out[sym] = {
            "symbol": sym,
            "name": meta["name"],
            "screener_sector": meta.get("screener_sector", ""),
            "last_close": round(float(s_arr[-1]), 2),
            "ema_20": round(ema20, 2),
            "above_ema20": above_ema20,
            "rs_ratio": rs_ratio,
            "rs_momentum": rs_momentum,
            "quadrant": quadrant,
            "ret_5d_pct": ret_5d,
            "ret_20d_pct": ret_20d,
            "sector_gate_pass": gate_pass,
        }
    return out


def analyze_multi_factor_vix(
    vix_candles: Optional[List[dict]],
    spot_vix: Optional[float] = None,
) -> Dict[str, Any]:
    """Evaluate India VIX Level + 3D/5D Slope + 60D Percentile (`U-032`)."""
    closes = [
        float(b.get("close") or 0.0)
        for b in (vix_candles or [])
        if isinstance(b, dict) and float(b.get("close") or 0.0) > 0
    ]
    current_vix = float(spot_vix or (closes[-1] if closes else 15.0) or 15.0)
    if closes and spot_vix and spot_vix > 0:
        closes = closes + [float(spot_vix)]

    vix_3d_pct = 0.0
    if len(closes) >= 4 and closes[-4] > 0:
        vix_3d_pct = round(((closes[-1] / closes[-4]) - 1.0) * 100.0, 2)
    vix_5d_pct = 0.0
    if len(closes) >= 6 and closes[-6] > 0:
        vix_5d_pct = round(((closes[-1] / closes[-6]) - 1.0) * 100.0, 2)

    pct_60d = 50.0
    if len(closes) >= 20:
        win = np.array(closes[-min(60, len(closes)) :], dtype=np.float64)
        pct_60d = round(float(np.mean(win <= current_vix) * 100.0), 1)

    vix_spike_gate = bool(vix_3d_pct > 12.0)
    return {
        "vix_level": round(current_vix, 2),
        "vix_3d_change_pct": vix_3d_pct,
        "vix_5d_change_pct": vix_5d_pct,
        "vix_percentile_60d": pct_60d,
        "vix_spike_gate": vix_spike_gate,
    }


def _fetch_global_macro_sync() -> Dict[str, Any]:
    """Single cached synchronous snapshot for S&P 500, Crude, USD/INR & US10Y (`U-037`, `U-038`, `U-045`)."""
    import yfinance as yf

    tickers = {
        "sp500": "^GSPC",
        "nasdaq": "^IXIC",
        "crude": "CL=F",
        "usdinr": "INR=X",
        "us10y": "^TNX",
    }
    snap: Dict[str, Any] = {}
    for k, sym in tickers.items():
        try:
            hist = yf.Ticker(sym).history(period="10d", interval="1d")
            if hist is not None and not hist.empty and len(hist) >= 2:
                cls = hist["Close"].dropna()
                if len(cls) >= 2:
                    last = float(cls.iloc[-1])
                    prev = float(cls.iloc[-2])
                    p5 = float(cls.iloc[-min(6, len(cls))])
                    snap[k] = {
                        "price": round(last, 4),
                        "chg_1d_pct": round(((last / prev) - 1.0) * 100.0, 2) if prev > 0 else 0.0,
                        "chg_5d_pct": round(((last / p5) - 1.0) * 100.0, 2) if p5 > 0 else 0.0,
                    }
        except Exception:
            continue

    usdinr_5d = float((snap.get("usdinr") or {}).get("chg_5d_pct") or 0.0)
    us10y_5d = float((snap.get("us10y") or {}).get("chg_5d_pct") or 0.0)
    crude_5d = float((snap.get("crude") or {}).get("chg_5d_pct") or 0.0)
    sp_1d = float((snap.get("sp500") or {}).get("chg_1d_pct") or 0.0)
    nq_1d = float((snap.get("nasdaq") or {}).get("chg_1d_pct") or 0.0)

    inr_stress_active = usdinr_5d > 0.60
    yield_shock_active = us10y_5d > 4.0
    global_risk_off = (sp_1d <= -1.4 and nq_1d <= -1.6) or crude_5d >= 6.0

    return {
        "assets": snap,
        "usdinr_5d_chg_pct": round(usdinr_5d, 2),
        "inr_stress_active": inr_stress_active,
        "yield_shock_active": yield_shock_active,
        "global_risk_off": global_risk_off,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


async def assess_global_macro_overlay() -> Dict[str, Any]:
    """Fetch cached global overnight impulse & USD/INR FX stress overlay (15m TTL)."""
    ck = "market:global_macro:v1"
    cached = await cache_get(ck)
    if isinstance(cached, dict) and "assets" in cached:
        return cached
    try:
        res = await asyncio.wait_for(run_in_scraper_executor(_fetch_global_macro_sync), timeout=3.0)
        await cache_set(ck, res, ttl=900)
        return res
    except Exception:
        return {
            "assets": {},
            "usdinr_5d_chg_pct": 0.0,
            "inr_stress_active": False,
            "yield_shock_active": False,
            "global_risk_off": False,
        }


def compute_sector_macro_tilt(sector_name: str, global_macro: Optional[Dict[str, Any]]) -> float:
    """
    Compute conviction tilt (`-4.0 .. +3.0`) under USD/INR FX depreciation (`U-038`)
    or Sovereign Yield Shock (`U-045`). Neutral 0.0 when no shock is active.
    """
    if not global_macro:
        return 0.0
    sec = (sector_name or "").lower()
    tilt = 0.0
    if global_macro.get("inr_stress_active"):
        if any(k in sec for k in ("it", "tech", "pharma", "health")):
            tilt += 3.0
        elif any(k in sec for k in ("bank", "financ", "nbfc", "auto", "energy")):
            tilt -= 3.0
    if global_macro.get("yield_shock_active"):
        if any(k in sec for k in ("bank", "financ", "nbfc", "realty")):
            tilt -= 2.0
    return tilt


def _choppiness_index(bars: Optional[List[dict]], period: int = 14) -> float:
    if not bars or len(bars) < period + 2:
        return 50.0
    win = bars[-(period + 1) :]
    trs: List[float] = []
    hi_list: List[float] = []
    lo_list: List[float] = []
    for i in range(1, len(win)):
        h = float(win[i].get("high") or win[i].get("close") or 0.0)
        l = float(win[i].get("low") or win[i].get("close") or 0.0)
        pc = float(win[i - 1].get("close") or 0.0)
        if h > 0 and l > 0 and pc > 0:
            trs.append(max(h - l, abs(h - pc), abs(l - pc)))
            hi_list.append(h)
            lo_list.append(l)
    if len(trs) < period:
        return 50.0
    rng = max(hi_list[-period:]) - min(lo_list[-period:])
    sum_tr = sum(trs[-period:])
    if rng <= 0 or sum_tr <= 0:
        return 61.8
    return round(float(100.0 * np.log10(sum_tr / rng) / np.log10(period)), 2)


def classify_4state_macro_regime(
    *,
    nifty_close: float = 0.0,
    nifty_ema20: float = 0.0,
    nifty_ema50: float = 0.0,
    nifty_adx: float = 22.0,
    vix_info: Optional[Dict[str, Any]] = None,
    breadth_info: Optional[Dict[str, Any]] = None,
    pcr_oi: Optional[float] = None,
    fii_net_3d_z: float = 0.0,
    benchmark_bars: Optional[List[dict]] = None,
) -> Dict[str, Any]:
    """
    Canonical 4-State Quantitative Macro Regime & Dynamic Entry Threshold Classifier (`U-033`, `U-049`):
      1. `BULL_TREND`         (`min_buy_score=70.0`, `min_ev_floor=1.5`, `min_rr_floor=2.0`, `size_mult=1.0`)
      2. `CHOP_RANGE`         (`min_buy_score=74.0`, `min_ev_floor=2.2`, `min_rr_floor=2.3`, `size_mult=0.75`)
      3. `HIGH_VOL_EXPANSION` (`min_buy_score=76.0`, `min_ev_floor=2.8`, `min_rr_floor=2.5`, `size_mult=0.60`)
      4. `BEAR_DISTRIBUTION`  (`min_buy_score=78.0`, `min_ev_floor=3.2`, `min_rr_floor=2.8`, `size_mult=0.40` / `0.0` Crash Lock)
    """
    v_meta = vix_info or {}
    b_meta = breadth_info or {}
    vix = float(v_meta.get("vix_level") or 15.0)
    vix_spike = bool(v_meta.get("vix_spike_gate"))
    b50 = b_meta.get("pct_above_50ema")
    b50_val = 50.0 if b50 is None else float(b50)
    dist_days = int(b_meta.get("distribution_days_25d") or 0)
    corr_20 = float(b_meta.get("pairwise_corr_20d") or 0.0)
    chop_idx = _choppiness_index(benchmark_bars)

    below_20 = nifty_close > 0 and nifty_ema20 > 0 and nifty_close < nifty_ema20
    below_50 = nifty_close > 0 and nifty_ema50 > 0 and nifty_close < nifty_ema50
    ema_bear = nifty_ema20 > 0 and nifty_ema50 > 0 and nifty_ema20 < nifty_ema50

    crash_lock = bool(
        (vix >= 28.0 and below_20 and below_50)
        or (vix >= 25.0 and below_50 and b50_val < 22.0)
        or (below_20 and below_50 and b50_val < 15.0)
    )

    nifty_daily_chg_pct = 0.0
    if benchmark_bars and len(benchmark_bars) >= 2:
        prev_c = float(benchmark_bars[-2].get("close") or 0.0)
        curr_c = float(benchmark_bars[-1].get("close") or 0.0)
        if prev_c > 0 and curr_c > 0:
            nifty_daily_chg_pct = ((curr_c - prev_c) / prev_c) * 100.0

    if crash_lock or (below_20 and below_50 and (dist_days >= 4 or b50_val < 32.0 or fii_net_3d_z <= -1.5)) or (ema_bear and below_50):
        quant_regime = "BEAR_DISTRIBUTION"
        legacy = "SEVERE_CRASH" if crash_lock else "STRESSED"
        score_floor = 82.0 if crash_lock else 78.0
        ev_floor = 4.5 if crash_lock else 3.2
        rr_floor = 3.0 if crash_lock else 2.8
        size_mult = 0.0 if crash_lock else 0.40
        prefer_pullback = True
    elif vix >= 21.0 or vix_spike:
        quant_regime = "HIGH_VOL_EXPANSION"
        legacy = "STRESSED"
        score_floor = 76.0
        ev_floor = 2.8
        rr_floor = 2.5
        size_mult = 0.60
        prefer_pullback = True
    elif chop_idx >= 54.0 or nifty_adx < 18.0 or dist_days >= 4 or below_20 or nifty_daily_chg_pct <= -0.75:
        quant_regime = "CHOP_RANGE"
        legacy = "STRESSED"
        score_floor = 76.0 if (dist_days >= 4 or below_20 or nifty_daily_chg_pct <= -0.75) else 74.0
        ev_floor = 2.8
        rr_floor = 2.3
        size_mult = 0.65
        prefer_pullback = True
    else:
        quant_regime = "BULL_TREND"
        legacy = "NORMAL"
        score_floor = 70.0
        ev_floor = 1.5
        rr_floor = 2.0
        size_mult = 1.0
        prefer_pullback = False

    if corr_20 > 0.55 and size_mult > 0:
        size_mult = round(size_mult * 0.80, 2)

    pcr_regime = "NEUTRAL"
    if pcr_oi is not None:
        if pcr_oi >= 1.45:
            pcr_regime = "OVERSOLD_CONTRARIAN_SUPPORT"
        elif pcr_oi <= 0.65:
            pcr_regime = "COMPLACENCY_CAUTION"

    zero_reason = None
    if crash_lock:
        zero_reason = (
            f"Macro Crash Lock active (VIX {vix:.1f}, Nifty below 20/50-EMA, breadth {b50_val:.0f}%). "
            "Preserving capital in cash until volatility stabilizes."
        )

    return {
        "quant_regime": quant_regime,
        "regime": legacy,
        "crash_lock_active": crash_lock,
        "min_buy_score": score_floor,
        "min_ev_floor": ev_floor,
        "min_rr_floor": rr_floor,
        "position_size_mult": size_mult,
        "prefer_pullback": prefer_pullback,
        "choppiness_index": chop_idx,
        "vix_3d_change_pct": float(v_meta.get("vix_3d_change_pct") or 0.0),
        "vix_spike_gate": vix_spike,
        "distribution_days_25d": dist_days,
        "pairwise_corr_20d": corr_20,
        "macro_beta_lock": bool(corr_20 > 0.55),
        "pcr_oi": pcr_oi,
        "pcr_regime": pcr_regime,
        "fii_net_3d_z": fii_net_3d_z,
        "zero_stock_reason": zero_reason,
    }
