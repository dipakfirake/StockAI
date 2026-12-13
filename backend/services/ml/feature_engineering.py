"""
Centralized Feature Engineering for ML and Deep Learning Models.

Universal Scale-Invariant Foundation Feature Architecture:
Provides:
- 36 scale-independent, normalized technical and macro features
- Dynamic ATR-relative target labeling (Triple Barrier) calibrated per stock
- Sequence builder for LSTM/Transformer (N, window, features) tensors
- Feature names registry (single source of truth)

Feature groups:
  Oscillators (5): rsi_14, rsi_z, macd_hist, stoch_k, cci_20
  Volatility (5): atr_pct, bb_pct_b, bb_width_norm, williams_r, mfi_14
  Trend/MA (6): ema9_ratio, ema21_ratio, ema_cross, golden_death_cont, adx_14, obv_ratio
  Momentum (5): price_return_5d, price_return_20d, price_acceleration, vol_ratio, rs_momentum_20d
  Market Structure (5): dist_52w_high, dist_52w_low, gap_flag, vol_spike, doji_flag
  Cyclical (4): week_day_sin, week_day_cos, month_sin, month_cos
  Universal Scale-Invariant & Macro Shock Features (6):
    atr_norm_return_5d, atr_norm_return_20d, log_turnover,
    candle_range_atr, macro_shock_proxy, catalyst_trend_score
"""

from __future__ import annotations

import numpy as np
import pandas as pd
from ta.momentum import RSIIndicator, StochasticOscillator, WilliamsRIndicator
from ta.trend import MACD, EMAIndicator, ADXIndicator, CCIIndicator, SMAIndicator
from ta.volatility import BollingerBands, AverageTrueRange
from ta.volume import OnBalanceVolumeIndicator, MFIIndicator

from backend.core.logging_config import get_logger

logger = get_logger(__name__)

# ─────────────────────────────────────────────────────
# Feature Registry (36 features, single source of truth)
# ─────────────────────────────────────────────────────
FEATURE_NAMES = [
    # Oscillators (5)
    "rsi_14", "rsi_z", "macd_hist", "stoch_k", "cci_20",
    # Volatility (5)
    "atr_pct", "bb_pct_b", "bb_width_norm", "williams_r", "mfi_14",
    # Trend & Moving Averages (6)
    "ema9_ratio", "ema21_ratio", "ema_cross", "golden_death_cont", "adx_14", "obv_ratio",
    # Momentum (5)
    "price_return_5d", "price_return_20d", "price_acceleration", "vol_ratio", "rs_momentum_20d",
    # Market Structure (5)
    "dist_52w_high", "dist_52w_low", "gap_flag", "vol_spike", "doji_flag",
    # Cyclical time features (4)
    "week_day_sin", "week_day_cos", "month_sin", "month_cos",
    # Universal Scale-Invariant & Macro Constraints (6)
    "atr_norm_return_5d", "atr_norm_return_20d", "log_turnover",
    "candle_range_atr", "macro_shock_proxy", "catalyst_trend_score",
    # Institutional Microstructure, Beta-Neutral Alpha, Regime & Delivery Conviction (12)
    "garman_klass_vol_14", "amihud_illiquidity", "choppiness_14", "mad_vol_ratio",
    "beta_60d", "idiosyncratic_alpha_20d", "nifty_trend_regime", "vix_norm",
    "vix_change_5d", "downside_dev_20d", "obv_price_divergence", "delivery_conviction_z",
]

N_FEATURES = len(FEATURE_NAMES)  # 48
SEQUENCE_LENGTH = 60              # bars of history fed to LSTM/Transformer

ALPHA_EXTRA_FEATURES = [
    "vcp_tightness_score", "ttm_squeeze_on", "ttm_momentum",
    "weekly_ema20_slope", "weekly_supertrend_dir",
    "avwap_52wh_dist", "avwap_52wl_dist",
    "udvol_ratio_10d", "udvol_ratio_20d",
    "clv_5d_weighted", "upper_wick_rejection",
    "overhead_supply_hvn_dist", "stage2_weinstein",
    "r_overnight_5d", "r_intraday_5d",
    "residual_alpha_5d", "sortino_mom_20d",
    "pead_drift_flag", "breakaway_gap_score",
    "hurst_60d", "kaufman_er_20", "atr_stability_vv",
    "cmf_20", "room_to_resistance_ratio",
]
ALPHA_EXTENDED_FEATURE_NAMES = FEATURE_NAMES + ALPHA_EXTRA_FEATURES  # 72
N_EXTENDED_FEATURES = len(ALPHA_EXTENDED_FEATURE_NAMES)


def normalize_ohlcv_df_corporate_actions(df: pd.DataFrame) -> pd.DataFrame:
    """
    Guardrail for LightGBM / BiLSTM / Transformer feature extraction & training:
    detects unadjusted ex-bonus / stock-split discontinuities (>= 25% drop or >= 85% reverse split
    persisting across both Open and Close) and rescales earlier rows proportionally so ML/DL models
    never interpret a 1:1 bonus (-50%) or 1:5 split (-80%) as a catastrophic price crash.
    """
    if df is None or len(df) < 3 or not {"Open", "High", "Low", "Close"}.issubset(df.columns):
        return df

    closes = df["Close"].to_numpy(dtype=np.float64)
    opens = df["Open"].to_numpy(dtype=np.float64)
    has_discontinuity = False
    for i in range(1, len(closes)):
        pc = closes[i - 1]
        co = opens[i]
        cc = closes[i]
        if pc > 0 and co > 0 and cc > 0:
            ro = co / pc
            rc = cc / pc
            if (ro <= 0.75 and rc <= 0.78) or (ro >= 1.85 and rc >= 1.80):
                has_discontinuity = True
                break
    if not has_discontinuity:
        return df

    out = df.copy()
    o_arr = out["Open"].to_numpy(dtype=np.float64, copy=True)
    h_arr = out["High"].to_numpy(dtype=np.float64, copy=True)
    l_arr = out["Low"].to_numpy(dtype=np.float64, copy=True)
    c_arr = out["Close"].to_numpy(dtype=np.float64, copy=True)
    v_arr = out["Volume"].to_numpy(dtype=np.float64, copy=True) if "Volume" in out.columns else None

    for i in range(1, len(c_arr)):
        pc = c_arr[i - 1]
        co = o_arr[i]
        cc = c_arr[i]
        if pc <= 0 or co <= 0 or cc <= 0:
            continue
        ro = co / pc
        rc = cc / pc
        if (ro <= 0.75 and rc <= 0.78) or (ro >= 1.85 and rc >= 1.80):
            factor = ro
            if 0.02 <= factor <= 25.0:
                o_arr[:i] *= factor
                h_arr[:i] *= factor
                l_arr[:i] *= factor
                c_arr[:i] *= factor
                if v_arr is not None:
                    v_arr[:i] = np.maximum(1.0, v_arr[:i] / factor)

    out["Open"] = o_arr
    out["High"] = h_arr
    out["Low"] = l_arr
    out["Close"] = c_arr
    if v_arr is not None:
        out["Volume"] = v_arr
    return out


def engineer_features(
    df: pd.DataFrame,
    nifty_df: pd.DataFrame | None = None,
    vix_df: pd.DataFrame | None = None,
    delivery_pct: float | None = None,
) -> pd.DataFrame:
    """
    Generate 48 scale-independent, normalized technical, microstructure, macro-regime,
    and institutional conviction features from OHLCV data (strictly causal — no bfill leakage).
    """
    df = normalize_ohlcv_df_corporate_actions(df.copy())

    # Ensure DatetimeIndex
    if "Date" in df.columns and not isinstance(df.index, pd.DatetimeIndex):
        df = df.set_index("Date")

    close = df["Close"]
    high = df["High"]
    low = df["Low"]
    volume = df["Volume"].replace(0, 1).astype(float)

    # ── 1. Oscillators ────────────────────────────────────────────────────────
    rsi = RSIIndicator(close=close, window=14).rsi()
    df["rsi_14"] = rsi
    df["rsi_z"] = (rsi - 50.0) / 15.0

    macd_ind = MACD(close=close, window_slow=26, window_fast=12, window_sign=9)
    df["macd_hist"] = macd_ind.macd_diff()

    stoch = StochasticOscillator(high=high, low=low, close=close, window=14, smooth_window=3)
    df["stoch_k"] = stoch.stoch()

    df["cci_20"] = CCIIndicator(high=high, low=low, close=close, window=20).cci()

    # ── 2. Volatility ─────────────────────────────────────────────────────────
    atr = AverageTrueRange(high=high, low=low, close=close, window=14).average_true_range()
    df["atr_pct"] = atr / (close + 1e-8)

    bb = BollingerBands(close=close, window=20, window_dev=2)
    bb_upper = bb.bollinger_hband()
    bb_lower = bb.bollinger_lband()
    bb_mid = bb.bollinger_mavg()
    df["bb_pct_b"] = (close - bb_lower) / (bb_upper - bb_lower + 1e-8)
    df["bb_width_norm"] = (bb_upper - bb_lower) / (bb_mid + 1e-8)

    df["williams_r"] = WilliamsRIndicator(high=high, low=low, close=close, lbp=14).williams_r()
    df["mfi_14"] = MFIIndicator(high=high, low=low, close=close, volume=volume, window=14).money_flow_index()

    # ── 3. Trend & Moving Averages ────────────────────────────────────────────
    ema9 = EMAIndicator(close=close, window=9).ema_indicator()
    ema21 = EMAIndicator(close=close, window=21).ema_indicator()
    ema50 = EMAIndicator(close=close, window=50).ema_indicator()
    sma200 = close.rolling(window=200, min_periods=20).mean()

    df["ema9_ratio"] = close / (ema9 + 1e-8) - 1.0
    df["ema21_ratio"] = close / (ema21 + 1e-8) - 1.0
    df["ema_cross"] = ema9 / (ema21 + 1e-8) - 1.0

    df["golden_death_cont"] = (ema50 - sma200) / (sma200 + 1e-8)
    df["adx_14"] = ADXIndicator(high=high, low=low, close=close, window=14).adx()

    obv = OnBalanceVolumeIndicator(close=close, volume=volume).on_balance_volume()
    obv_sma = SMAIndicator(close=obv, window=20).sma_indicator()
    df["obv_ratio"] = obv / (obv_sma.abs() + 1e-8)

    # ── 4. Momentum ──────────────────────────────────────────────────────────
    df["price_return_5d"] = close / close.shift(5) - 1.0
    df["price_return_20d"] = close / close.shift(20) - 1.0
    df["price_acceleration"] = df["price_return_5d"] - (df["price_return_20d"] / 4.0)

    vol_sma20 = SMAIndicator(close=volume, window=20).sma_indicator()
    df["vol_ratio"] = volume / (vol_sma20 + 1e-8)

    # Market Relative Strength vs Nifty 50
    if nifty_df is not None and not nifty_df.empty and "nifty_return_20d" in nifty_df.columns:
        nifty_aligned = nifty_df["nifty_return_20d"].reindex(df.index, method="nearest")
        df["rs_momentum_20d"] = df["price_return_20d"] - nifty_aligned
    else:
        df["rs_momentum_20d"] = df["price_acceleration"]

    # ── 5. Market Structure ──────────────────────────────────────────────────
    rolling_52w_high = high.rolling(window=252, min_periods=20).max()
    rolling_52w_low = low.rolling(window=252, min_periods=20).min()
    df["dist_52w_high"] = (rolling_52w_high - close) / (close + 1e-8)
    df["dist_52w_low"] = (close - rolling_52w_low) / (close + 1e-8)

    prev_close = close.shift(1)
    open_price = df["Open"]
    df["gap_flag"] = np.where(open_price > prev_close * 1.005, 1.0,
                     np.where(open_price < prev_close * 0.995, -1.0, 0.0))

    df["vol_spike"] = np.where(volume > vol_sma20 * 2.5, 1.0, 0.0)

    body = (close - df["Open"]).abs()
    candle_range = (high - low).replace(0, 1e-8)
    df["doji_flag"] = np.where(body / candle_range < 0.05, 1.0, 0.0)

    # ── 6. Cyclical Time Features ─────────────────────────────────────────────
    idx = df.index
    try:
        dow = idx.dayofweek.astype(float)
        month = idx.month.astype(float)
    except AttributeError:
        dt_idx = pd.to_datetime(idx)
        dow = dt_idx.dayofweek.astype(float)
        month = dt_idx.month.astype(float)

    df["week_day_sin"] = np.sin(2 * np.pi * dow / 5.0)
    df["week_day_cos"] = np.cos(2 * np.pi * dow / 5.0)
    df["month_sin"] = np.sin(2 * np.pi * (month - 1) / 12.0)
    df["month_cos"] = np.cos(2 * np.pi * (month - 1) / 12.0)

    # ── 7. Universal Scale-Invariant & Macro Constraint Features ──────────────
    # A) Volatility-Normalized Returns: Removes small vs large-cap magnitude bias
    atr_safe = df["atr_pct"].clip(lower=0.005)
    df["atr_norm_return_5d"] = (df["price_return_5d"] / atr_safe).clip(-10.0, 10.0)
    df["atr_norm_return_20d"] = (df["price_return_20d"] / atr_safe).clip(-10.0, 10.0)

    # B) Log Turnover: Dimensionless liquidity and market cap embedding
    turnover = close * volume
    df["log_turnover"] = (np.log10(turnover.clip(lower=1.0)) / 10.0).clip(0.0, 2.0)

    # C) Relative Candle Range: Measures expansion relative to normal volatility
    # Detects circuit limit lockups (range ~ 0) vs wide-range panic or breakout bars (> 3.0)
    df["candle_range_atr"] = (candle_range / (atr + 1e-8)).clip(0.0, 10.0)

    # D) Macro Volatility Shock Proxy: Measures regime shifts (wars, inflation surges, oil hikes)
    # Detects sudden regime cluster jumps: 14d ATR expanding relative to 60d ATR
    atr_60_raw = AverageTrueRange(high=high, low=low, close=close, window=60).average_true_range()
    atr_60 = atr_60_raw.ffill().fillna(atr)
    df["macro_shock_proxy"] = ((atr / (atr_60 + 1e-8)) - 1.0).clip(-3.0, 5.0)

    # E) Structural Positive Catalyst Trend Alignment Score
    # Evaluates multi-timeframe bull stacking: [EMA9 > EMA21, EMA21 > EMA50, EMA50 > SMA200]
    c1 = (close > ema9).astype(float)
    c2 = (ema9 > ema21).astype(float)
    c3 = (ema21 > ema50).astype(float)
    c4 = (ema50 > sma200).astype(float)
    df["catalyst_trend_score"] = ((c1 + c2 + c3 + c4) / 2.0 - 1.0).clip(-1.0, 1.0)

    # ── 8. Institutional Microstructure, Beta-Neutral Alpha & Regime (12) ────
    safe_open = df["Open"].clip(lower=1e-6)
    safe_low = low.clip(lower=1e-6)
    ratio_hl = (high / safe_low).clip(lower=1.0, upper=4.0)
    ratio_co = (close / safe_open).clip(lower=0.25, upper=4.0)
    gk_var = (0.5 * (np.log(ratio_hl) ** 2) - (2.0 * np.log(2.0) - 1.0) * (np.log(ratio_co) ** 2)).clip(lower=0.0)
    df["garman_klass_vol_14"] = np.sqrt(gk_var.rolling(window=14, min_periods=3).mean().fillna(0.0)).clip(0.0, 0.25)

    daily_ret = close.pct_change().fillna(0.0)
    turnover_cr = (turnover / 1e7).clip(lower=0.05)
    df["amihud_illiquidity"] = np.log1p(daily_ret.abs() / turnover_cr).rolling(window=14, min_periods=3).mean().fillna(0.0).clip(0.0, 3.0)

    tr_series = np.maximum(
        high - low,
        np.maximum((high - prev_close).abs(), (low - prev_close).abs()),
    ).fillna(high - low)
    tr_sum14 = tr_series.rolling(window=14, min_periods=5).sum()
    rng14 = (high.rolling(window=14, min_periods=5).max() - low.rolling(window=14, min_periods=5).min()).clip(lower=1e-6)
    chop14 = 100.0 * np.log10((tr_sum14 / rng14).clip(lower=1.0)) / np.log10(14.0)
    df["choppiness_14"] = ((chop14 - 50.0) / 25.0).fillna(0.0).clip(-1.5, 1.5)

    med_tr20 = tr_series.rolling(window=20, min_periods=5).median().clip(lower=1e-6)
    df["mad_vol_ratio"] = ((atr / (1.4826 * med_tr20)) - 1.0).fillna(0.0).clip(-1.0, 5.0)

    # Nifty Beta-Neutral Alpha & Regime Alignment (strictly causal ffill)
    if nifty_df is not None and not nifty_df.empty:
        n_close_col = "Close" if "Close" in nifty_df.columns else ("close" if "close" in nifty_df.columns else None)
        if n_close_col is not None:
            n_close = nifty_df[n_close_col].reindex(df.index, method="ffill").astype(float)
            n_ret1 = n_close.pct_change().fillna(0.0)
            n_ret20 = (n_close / n_close.shift(20) - 1.0).fillna(0.0)
            cov60 = daily_ret.rolling(window=60, min_periods=20).cov(n_ret1)
            var60 = n_ret1.rolling(window=60, min_periods=20).var().clip(lower=1e-8)
            beta = (cov60 / var60).fillna(1.0).clip(-1.0, 3.0)
            df["beta_60d"] = beta
            df["idiosyncratic_alpha_20d"] = (df["price_return_20d"].fillna(0.0) - (beta * n_ret20)).clip(-1.0, 1.0)
            n_ema20 = n_close.ewm(span=20, adjust=False).mean()
            n_ema50 = n_close.ewm(span=50, adjust=False).mean()
            df["nifty_trend_regime"] = ((n_ema20 - n_ema50) / (n_ema50 + 1e-8)).fillna(0.0).clip(-0.3, 0.3)
        elif "nifty_return_20d" in nifty_df.columns:
            n_ret20 = nifty_df["nifty_return_20d"].reindex(df.index, method="ffill").fillna(0.0)
            df["beta_60d"] = 1.0
            df["idiosyncratic_alpha_20d"] = (df["price_return_20d"].fillna(0.0) - n_ret20).clip(-1.0, 1.0)
            df["nifty_trend_regime"] = (n_ret20 * 1.5).clip(-0.3, 0.3)
        else:
            df["beta_60d"] = 1.0
            df["idiosyncratic_alpha_20d"] = df["price_return_20d"].fillna(0.0).clip(-1.0, 1.0)
            df["nifty_trend_regime"] = 0.0
    else:
        df["beta_60d"] = 1.0
        df["idiosyncratic_alpha_20d"] = df["price_return_20d"].fillna(0.0).clip(-1.0, 1.0)
        df["nifty_trend_regime"] = 0.0

    # India VIX Macro Fear Regime (causal alignment, neutral 15.0 fallback)
    if vix_df is not None and not vix_df.empty:
        v_col = "Close" if "Close" in vix_df.columns else ("close" if "close" in vix_df.columns else None)
        if v_col is not None:
            v_series = vix_df[v_col].reindex(df.index, method="ffill").astype(float)
            df["vix_norm"] = ((v_series - 15.0) / 10.0).fillna(0.0).clip(-1.5, 4.0)
            df["vix_change_5d"] = v_series.pct_change(5).fillna(0.0).clip(-1.0, 2.0)
        else:
            df["vix_norm"] = 0.0
            df["vix_change_5d"] = 0.0
    else:
        df["vix_norm"] = 0.0
        df["vix_change_5d"] = 0.0

    neg_ret = np.minimum(daily_ret, 0.0)
    df["downside_dev_20d"] = np.sqrt((neg_ret ** 2).rolling(window=20, min_periods=5).mean().fillna(0.0)).clip(0.0, 0.25)

    obv_chg10 = obv.diff(10) / (obv.rolling(window=20, min_periods=5).std() + 1e-6)
    px_chg10 = close.diff(10) / (atr * 3.16 + 1e-6)
    df["obv_price_divergence"] = (np.tanh(obv_chg10.fillna(0.0)) - np.tanh(px_chg10.fillna(0.0))).clip(-2.0, 2.0)

    if delivery_pct is not None and np.isfinite(float(delivery_pct)):
        deliv_z = (float(delivery_pct) - 45.0) / 20.0
        up_bias = np.where(close >= prev_close.fillna(close), 1.0, -0.5)
        df["delivery_conviction_z"] = np.clip(deliv_z * up_bias, -2.0, 2.0)
    elif "delivery_pct" in df.columns:
        deliv_series = df["delivery_pct"].astype(float).ffill().fillna(45.0)
        up_bias = np.where(close >= prev_close.fillna(close), 1.0, -0.5)
        df["delivery_conviction_z"] = (((deliv_series - 45.0) / 20.0) * up_bias).clip(-2.0, 2.0)
    else:
        up_vol = volume.where(close >= prev_close.fillna(close), 0.0).rolling(window=10, min_periods=3).sum()
        tot_vol = (volume.rolling(window=10, min_periods=3).sum() + 1e-6)
        df["delivery_conviction_z"] = (((up_vol / tot_vol) - 0.5) * 2.5).fillna(0.0).clip(-2.0, 2.0)

    # Strictly causal forward fill + zero fill (never bfill, preventing lookahead leakage)
    for col in FEATURE_NAMES:
        if col in df.columns:
            df[col] = df[col].replace([np.inf, -np.inf], np.nan).ffill().fillna(0.0)

    # ── Phase 3 Extended Causal Alpha Features (U-052..U-080) ────────────────────
    # Strictly causal (uses <= t rolling/expanding windows only)
    rng_pct = (high - low) / (close + 1e-8)
    r5 = rng_pct.rolling(5, min_periods=2).mean()
    r20 = rng_pct.rolling(20, min_periods=5).mean()
    vol_dry = (volume.rolling(5, min_periods=2).mean() / (vol_sma20 + 1e-8)).clip(0.0, 3.0)
    df["vcp_tightness_score"] = np.clip((1.0 - (r5 / (r20 + 1e-8))) * np.where(vol_dry < 0.85, 1.2, 0.7), -1.0, 1.5).fillna(0.0)

    # TTM Squeeze (BB width vs Keltner 20x1.5*ATR width) + LinReg momentum proxy
    kc_width = (3.0 * atr) / (close + 1e-8)
    bb_w_raw = (df["bb_width_norm"] if "bb_width_norm" in df.columns else rng_pct)
    df["ttm_squeeze_on"] = np.where(bb_w_raw < kc_width, 1.0, 0.0).astype(float)
    mid_donchian = (high.rolling(20, min_periods=5).max() + low.rolling(20, min_periods=5).min()) / 2.0
    sma20_px = close.rolling(20, min_periods=5).mean().ffill().fillna(close)
    df["ttm_momentum"] = ((close - (mid_donchian + sma20_px) / 2.0) / (atr + 1e-8)).clip(-4.0, 4.0).fillna(0.0)

    # Weekly causal trend proxy from 5-bar stepped EMA100 (~20W)
    ema100_px = close.ewm(span=100, adjust=False).mean()
    df["weekly_ema20_slope"] = ema100_px.pct_change(5).clip(-0.25, 0.25).fillna(0.0)
    df["weekly_supertrend_dir"] = np.where(close > ema100_px, 1.0, -1.0)

    # Causal Anchor-VWAP proxies from rolling 252d High/Low
    pv_series = close * volume
    cum_pv = pv_series.cumsum()
    cum_v = volume.cumsum() + 1e-8
    roll_hi_252 = high.rolling(252, min_periods=20).max()
    roll_lo_252 = low.rolling(252, min_periods=20).min()
    is_new_hi = (high >= roll_hi_252).astype(int)
    is_new_lo = (low <= roll_lo_252).astype(int)
    hi_anchor_pv = cum_pv.where(is_new_hi == 1).ffill().fillna(0.0)
    hi_anchor_v = cum_v.where(is_new_hi == 1).ffill().fillna(0.0)
    lo_anchor_pv = cum_pv.where(is_new_lo == 1).ffill().fillna(0.0)
    lo_anchor_v = cum_v.where(is_new_lo == 1).ffill().fillna(0.0)
    avwap_hi = np.where((cum_v - hi_anchor_v) > 1e-6, (cum_pv - hi_anchor_pv) / (cum_v - hi_anchor_v + 1e-8), close)
    avwap_lo = np.where((cum_v - lo_anchor_v) > 1e-6, (cum_pv - lo_anchor_pv) / (cum_v - lo_anchor_v + 1e-8), close)
    df["avwap_52wh_dist"] = ((close - avwap_hi) / (atr + 1e-8)).clip(-5.0, 5.0)
    df["avwap_52wl_dist"] = ((close - avwap_lo) / (atr + 1e-8)).clip(-5.0, 5.0)

    # Up-Volume / Down-Volume Ratio (10D & 20D)
    up_v = volume.where(close >= prev_close.fillna(close), 0.0)
    dn_v = volume.where(close < prev_close.fillna(close), 0.0)
    df["udvol_ratio_10d"] = np.log1p(up_v.rolling(10, min_periods=3).sum() / (dn_v.rolling(10, min_periods=3).sum() + 1.0)).clip(0.0, 3.0).fillna(0.69)
    df["udvol_ratio_20d"] = np.log1p(up_v.rolling(20, min_periods=5).sum() / (dn_v.rolling(20, min_periods=5).sum() + 1.0)).clip(0.0, 3.0).fillna(0.69)

    # Close Location Value (CLV) & Upper Wick Rejection
    open_px = df["Open"].astype(float)
    clv = ((2.0 * close - high - low) / (high - low + 1e-8)).clip(-1.0, 1.0)
    df["clv_5d_weighted"] = clv.rolling(5, min_periods=2).mean().fillna(0.0)
    upper_wick = (high - np.maximum(open_px, close)) / (high - low + 1e-8)
    df["upper_wick_rejection"] = upper_wick.rolling(3, min_periods=1).mean().clip(0.0, 1.0).fillna(0.0)

    # Overhead Supply Distance & Weinstein Stage 2
    df["overhead_supply_hvn_dist"] = ((roll_hi_252 - close) / (atr + 1e-8)).clip(0.0, 15.0).fillna(0.0)
    sma150_px = close.rolling(150, min_periods=30).mean().ffill().fillna(close)
    df["stage2_weinstein"] = np.where(
        (close > sma150_px) & (sma150_px.diff(10).fillna(0.0) > 0) & (close >= 0.85 * roll_hi_252.fillna(close)),
        1.0,
        0.0,
    )

    # Overnight vs Intraday Return Decomposition (5D cumulative)
    r_on = (open_px / (prev_close + 1e-8) - 1.0).clip(-0.20, 0.20).fillna(0.0)
    r_id = (close / (open_px + 1e-8) - 1.0).clip(-0.20, 0.20).fillna(0.0)
    df["r_overnight_5d"] = r_on.rolling(5, min_periods=1).sum().clip(-0.5, 0.5).fillna(0.0)
    df["r_intraday_5d"] = r_id.rolling(5, min_periods=1).sum().clip(-0.5, 0.5).fillna(0.0)

    # 5D Residual Alpha vs Nifty & 20D Sortino Momentum
    if "nifty_ret_5d" in df.columns:
        df["residual_alpha_5d"] = (df["price_return_5d"] - df.get("beta_60d", 1.0) * df["nifty_ret_5d"]).clip(-0.5, 0.5).fillna(0.0)
    else:
        df["residual_alpha_5d"] = df["price_return_5d"].clip(-0.5, 0.5).fillna(0.0)
    df["sortino_mom_20d"] = (df["price_return_20d"] / (df["downside_dev_20d"] + 0.005)).clip(-8.0, 8.0).fillna(0.0)

    # PEAD Drift & Breakaway Gap Score
    rvol_s = (volume / (vol_sma20 + 1e-8)).fillna(1.0)
    pead_hit = ((rvol_s >= 2.5) & (daily_ret >= 0.03) & (clv >= 0.6)).astype(float)
    df["pead_drift_flag"] = pead_hit.rolling(10, min_periods=1).max().fillna(0.0)
    df["breakaway_gap_score"] = np.where((r_on >= 0.015) & (rvol_s >= 1.8) & (clv >= 0.65), np.clip(r_on * 20.0, 0.0, 2.0), 0.0)

    # 60D Hurst-proxy (Variance Ratio log2(var20 / (4 * var5)) + 0.5) & Kaufman Efficiency Ratio
    var5 = daily_ret.rolling(60, min_periods=20).var() + 1e-10
    ret4 = close.pct_change(4).fillna(0.0)
    var20 = ret4.rolling(60, min_periods=20).var() + 1e-10
    df["hurst_60d"] = np.clip(0.5 + 0.25 * np.log((var20 / (4.0 * var5)).clip(0.25, 4.0)), 0.1, 0.9).fillna(0.5)
    net_move_20 = close.diff(20).abs()
    sum_move_20 = close.diff(1).abs().rolling(20, min_periods=5).sum() + 1e-8
    df["kaufman_er_20"] = (net_move_20 / sum_move_20).clip(0.0, 1.0).fillna(0.3)

    # Volatility-of-Volatility (ATR Stability) & Chaikin Money Flow (CMF 20)
    atr_p_s = df["atr_pct"]
    df["atr_stability_vv"] = (atr_p_s.rolling(20, min_periods=5).std() / (atr_p_s.rolling(20, min_periods=5).mean() + 1e-6)).clip(0.0, 2.0).fillna(0.2)
    mfv = clv * volume
    df["cmf_20"] = (mfv.rolling(20, min_periods=5).sum() / (volume.rolling(20, min_periods=5).sum() + 1e-8)).clip(-1.0, 1.0).fillna(0.0)

    # Overhead Room-to-Resistance Ratio (distance to 52W High / 1.5*ATR SL)
    sl_dist = 1.5 * atr + 1e-8
    df["room_to_resistance_ratio"] = ((roll_hi_252 - close).clip(lower=0.0) / sl_dist).clip(0.0, 10.0).fillna(2.0)

    for col in ALPHA_EXTRA_FEATURES:
        if col in df.columns:
            df[col] = df[col].replace([np.inf, -np.inf], np.nan).ffill().fillna(0.0)

    return df


def compute_cross_sectional_ranks(frames_by_symbol: dict[str, pd.DataFrame]) -> dict[str, dict[str, float]]:
    """U-051: Compute latest daily cross-sectional percentile ranks across universe."""
    rows = []
    for sym, df in (frames_by_symbol or {}).items():
        if df is None or df.empty:
            continue
        last = df.iloc[-1]
        rows.append({
            "symbol": sym,
            "ret20": float(last.get("price_return_20d", 0.0) or 0.0),
            "sortino": float(last.get("sortino_mom_20d", 0.0) or 0.0),
            "rsi14": float(last.get("rsi_14", 50.0) or 50.0),
            "rvol": float(last.get("vol_ratio", 1.0) or 1.0),
            "atr_pct": float(last.get("atr_pct", 0.02) or 0.02),
        })
    if not rows:
        return {}
    rdf = pd.DataFrame(rows).set_index("symbol")
    out: dict[str, dict[str, float]] = {}
    for col, out_k in [
        ("ret20", "rank_ret20"),
        ("sortino", "rank_sharpe60"),
        ("rsi14", "rank_rsi14"),
        ("rvol", "rank_rvol"),
        ("atr_pct", "rank_atr_pct"),
    ]:
        ranks = rdf[col].rank(pct=True)
        for sym, val in ranks.items():
            out.setdefault(str(sym), {})[out_k] = round(float(val), 4)
    return out


def compute_excess_return_triple_barrier_labels(
    df: pd.DataFrame,
    nifty_df: pd.DataFrame | None = None,
    horizon: int = 11,
    k_profit: float = 2.0,
    k_sl: float = 1.2,
    cost_pct: float = 0.0030,
) -> pd.DataFrame:
    """
    U-081 & U-082: Excess-return triple-barrier labeling (`r_stock - beta * r_nifty`)
    plus continuous forward MFE/ATR and MAE/ATR regression targets.
    """
    out = compute_triple_barrier_path_labels(
        df,
        horizon=horizon,
        k_profit=k_profit,
        k_sl=k_sl,
        cost_pct=cost_pct,
    )
    closes = out["Close"].to_numpy(dtype=np.float64)
    highs = out["High"].to_numpy(dtype=np.float64)
    lows = out["Low"].to_numpy(dtype=np.float64)
    atrs = (out["atr_pct"].to_numpy(dtype=np.float64) * closes) if "atr_pct" in out.columns else np.maximum(closes * 0.02, 1e-6)
    betas = out["beta_60d"].to_numpy(dtype=np.float64) if "beta_60d" in out.columns else np.ones(len(out))

    nifty_closes = None
    if nifty_df is not None and not nifty_df.empty:
        nc = "Close" if "Close" in nifty_df.columns else ("close" if "close" in nifty_df.columns else None)
        if nc:
            nifty_closes = nifty_df[nc].reindex(out.index, method="ffill").to_numpy(dtype=np.float64)

    n = len(out)
    excess_ret = np.full(n, np.nan, dtype=np.float64)
    mfe_atr = np.full(n, np.nan, dtype=np.float64)
    mae_atr = np.full(n, np.nan, dtype=np.float64)
    for i in range(n - horizon):
        c0 = closes[i]
        a0 = max(atrs[i], c0 * 0.005, 1e-6)
        if c0 <= 0:
            continue
        fwd_hi = float(np.max(highs[i + 1 : i + 1 + horizon]))
        fwd_lo = float(np.min(lows[i + 1 : i + 1 + horizon]))
        mfe_atr[i] = round((fwd_hi - c0) / a0, 4)
        mae_atr[i] = round((c0 - fwd_lo) / a0, 4)
        stock_r = (closes[i + horizon] / c0) - 1.0
        mkt_r = 0.0
        if nifty_closes is not None and nifty_closes[i] > 0:
            mkt_r = (nifty_closes[i + horizon] / nifty_closes[i]) - 1.0
        excess_ret[i] = stock_r - (float(np.clip(betas[i], 0.2, 2.5)) * mkt_r)

    out["excess_fwd_return"] = excess_ret
    out["mfe_atr"] = mfe_atr
    out["mae_atr"] = mae_atr
    return out


def compute_triple_barrier_path_labels(
    df: pd.DataFrame,
    horizon: int = 11,
    k_profit: float = 2.0,
    k_sl: float = 1.2,
    cost_pct: float = 0.0020,
    min_sl_pct: float = 0.020,
    max_sl_pct: float = 0.080,
    min_pt_pct: float = 0.040,
    max_pt_pct: float = 0.180,
) -> pd.DataFrame:
    """
    Exact path-dependent High/Low Triple-Barrier labeling (simulates real 11-day Swing trades
    after brokerage/STT cost_pct=0.20%, treating same-bar ambiguous touches conservatively as SL-first).

    Outputs columns:
      - target: 2 = BUY (Upper PT hit before SL), 0 = SELL (Lower downside hit before upside), 1 = HOLD
      - fwd_return: realized path-dependent return net of cost_pct
      - dyn_threshold: PT distance used
    """
    out = df.copy()
    closes = out["Close"].to_numpy(dtype=np.float64)
    highs = out["High"].to_numpy(dtype=np.float64)
    lows = out["Low"].to_numpy(dtype=np.float64)
    if "atr_pct" in out.columns:
        atr_pcts = out["atr_pct"].to_numpy(dtype=np.float64)
    else:
        atr_s = AverageTrueRange(high=out["High"], low=out["Low"], close=out["Close"], window=14).average_true_range()
        atr_pcts = (atr_s / (out["Close"] + 1e-8)).fillna(0.025).to_numpy(dtype=np.float64)

    n = len(closes)
    targets = np.ones(n, dtype=np.int64)
    fwd_rets = np.zeros(n, dtype=np.float64)
    pt_dists = np.clip(k_profit * np.maximum(atr_pcts, 0.015), min_pt_pct, max_pt_pct)
    sl_dists = np.clip(k_sl * np.maximum(atr_pcts, 0.015), min_sl_pct, max_sl_pct)

    for i in range(n - 1):
        entry = closes[i]
        if entry <= 0.0:
            continue
        pt_pct = max(pt_dists[i], 2.0 * sl_dists[i])
        pt_pct = min(pt_pct, max_pt_pct)
        sl_pct = sl_dists[i]

        up_barrier = entry * (1.0 + pt_pct + cost_pct)
        dn_barrier = entry * (1.0 - sl_pct)
        short_pt = entry * (1.0 - pt_pct - cost_pct)

        end_idx = min(n, i + 1 + horizon)
        outcome = 1
        realized = (closes[min(n - 1, i + horizon)] / entry - 1.0) - cost_pct

        # Long simulation first, conservative SL-first tie break on same bar
        long_hit_up = False
        long_stopped = False
        for j in range(i + 1, end_idx):
            hit_sl = lows[j] <= dn_barrier
            hit_up = highs[j] >= up_barrier
            if hit_sl:
                long_stopped = True
                realized = -sl_pct - cost_pct
                break
            if hit_up:
                long_hit_up = True
                realized = pt_pct
                break

        if long_hit_up:
            outcome = 2
        else:
            # Check clean bearish breakdown (short PT before long upside stop)
            for j in range(i + 1, end_idx):
                hit_bear_sl = highs[j] >= entry * (1.0 + sl_pct)
                hit_bear_pt = lows[j] <= short_pt
                if hit_bear_sl:
                    break
                if hit_bear_pt:
                    outcome = 0
                    realized = -pt_pct
                    break

        targets[i] = outcome
        fwd_rets[i] = realized

    # Tail horizon rows cannot be verified -> mark NaN in fwd_return so training ignores end bars cleanly
    if horizon > 0 and n > horizon:
        fwd_rets[-horizon:] = np.nan

    out["dyn_threshold"] = pt_dists
    out["fwd_return"] = fwd_rets
    out["target"] = targets
    return out


def compute_pre_buy_limit_labels(
    df: pd.DataFrame,
    fill_window: int = 4,
    hold_horizon: int = 11,
    cost_pct: float = 0.0020,
) -> pd.DataFrame:
    """
    Two-Stage Predictive Limit-Order Labels:
      1. pullback_fill (0/1): Did CMP pull back into the structural Best Buy limit price
         within [t+1 .. t+fill_window] sessions?
      2. t2_given_best_buy (0/1, NaN when not filled): Conditioned on filling at Best Buy,
         did Target T2 (>= 2.0:1 R:R) hit strictly BEFORE Stop Loss within hold_horizon bars?
    """
    out = df.copy()
    opens = out["Open"].to_numpy(dtype=np.float64)
    highs = out["High"].to_numpy(dtype=np.float64)
    lows = out["Low"].to_numpy(dtype=np.float64)
    closes = out["Close"].to_numpy(dtype=np.float64)
    ema21 = EMAIndicator(close=out["Close"], window=21).ema_indicator().ffill().fillna(out["Close"]).to_numpy(dtype=np.float64)
    if "atr_pct" in out.columns:
        atr_pcts = out["atr_pct"].to_numpy(dtype=np.float64)
    else:
        atr_s = AverageTrueRange(high=out["High"], low=out["Low"], close=out["Close"], window=14).average_true_range()
        atr_pcts = (atr_s / (out["Close"] + 1e-8)).fillna(0.025).to_numpy(dtype=np.float64)

    n = len(closes)
    pullback_fill = np.full(n, np.nan, dtype=np.float64)
    t2_given_best_buy = np.full(n, np.nan, dtype=np.float64)

    for i in range(n - (fill_window + hold_horizon)):
        c = closes[i]
        a_pct = float(np.clip(atr_pcts[i], 0.015, 0.06))
        if c <= 0.0:
            continue
        atr_px = c * a_pct
        best_buy = min(c, max(ema21[i], c - 0.65 * atr_px))
        if best_buy <= 0.0:
            continue

        fill_idx = -1
        for f in range(i + 1, i + 1 + fill_window):
            if lows[f] <= best_buy * 1.004:
                fill_idx = f
                break

        if fill_idx < 0:
            pullback_fill[i] = 0.0
            continue

        pullback_fill[i] = 1.0
        entry_px = min(opens[fill_idx], best_buy) if opens[fill_idx] > 0 else best_buy
        sl_pct = float(np.clip(1.5 * a_pct, 0.020, 0.085))
        t2_pct = float(np.clip(max(2.05 * sl_pct, 2.8 * a_pct), 0.045, 0.18))
        sl_px = entry_px * (1.0 - sl_pct)
        t2_px = entry_px * (1.0 + t2_pct + cost_pct)

        won_t2 = 0.0
        for h_idx in range(fill_idx + 1, min(n, fill_idx + 1 + hold_horizon)):
            if lows[h_idx] <= sl_px:
                won_t2 = 0.0
                break
            if highs[h_idx] >= t2_px:
                won_t2 = 1.0
                break
        t2_given_best_buy[i] = won_t2

    out["pullback_fill"] = pullback_fill
    out["t2_given_best_buy"] = t2_given_best_buy
    return out


def compute_target_volatility_adaptive(
    df: pd.DataFrame,
    horizon: int = 10,
    k_atr: float = 1.75,
    min_thresh: float = 0.02,
    max_thresh: float = 0.12,
) -> pd.DataFrame:
    """
    Compute 3-class target using a Volatility-Calibrated Dynamic Barrier.
    Threshold_t = clip(k_atr * ATR_pct_t, min_thresh, max_thresh).

    0 = SELL (fwd_return < -threshold)
    1 = HOLD (-threshold <= fwd_return <= threshold)
    2 = BUY (fwd_return > threshold)
    """
    df = df.copy()
    fwd_return = df["Close"].shift(-horizon) / df["Close"] - 1.0
    df["fwd_return"] = fwd_return

    if "atr_pct" not in df.columns:
        atr = AverageTrueRange(high=df["High"], low=df["Low"], close=df["Close"], window=14).average_true_range()
        atr_pct = atr / (df["Close"] + 1e-8)
    else:
        atr_pct = df["atr_pct"]

    dyn_threshold = (k_atr * atr_pct).clip(lower=min_thresh, upper=max_thresh)
    df["dyn_threshold"] = dyn_threshold

    df["target"] = np.where(
        fwd_return > dyn_threshold, 2,
        np.where(fwd_return < -dyn_threshold, 0, 1)
    ).astype(int)
    return df


def compute_target_3class(
    df: pd.DataFrame,
    horizon: int = 5,
    threshold: float = 0.015,
) -> pd.DataFrame:
    """
    Backward-compatible wrapper.
    If dynamic threshold is possible, use volatility adaptive target.
    """
    return compute_target_volatility_adaptive(df, horizon=horizon)


_RATIO_MULT_20 = frozenset({
    "atr_pct", "ema9_ratio", "ema21_ratio", "ema_cross", "golden_death_cont",
    "price_return_5d", "price_return_20d", "price_acceleration", "rs_momentum_20d",
    "garman_klass_vol_14", "idiosyncratic_alpha_20d", "nifty_trend_regime", "downside_dev_20d",
})


def _scale_feature_value(name: str, val: float) -> float:
    """Scale a single feature using the exact production normalization rules."""
    v = float(val) if np.isfinite(val) else 0.0
    if name in ("rsi_14", "stoch_k", "mfi_14"):
        v = (v - 50.0) / 25.0
    elif name == "williams_r":
        v = (v + 50.0) / 25.0
    elif name == "cci_20":
        v = v / 100.0
    elif name == "adx_14":
        v = (v - 25.0) / 15.0
    elif name in _RATIO_MULT_20:
        v = v * 20.0
    return float(np.clip(v, -10.0, 10.0))


def normalize_feature_dict(feat_map: dict[str, float], col_names: list[str] | None = None) -> list[float]:
    """Scale a single raw feature dict identically to normalize_feature_matrix."""
    names = col_names or FEATURE_NAMES
    return [_scale_feature_value(name, float(feat_map.get(name, 0.0) or 0.0)) for name in names]


def normalize_feature_matrix(arr: np.ndarray, col_names: list[str] | None = None) -> np.ndarray:
    """
    Scale-balance all 48 features into ~[-3, +3] BEFORE [-10, 10] clipping so raw 0..100
    oscillators (rsi_14, stoch_k, cci_20, williams_r, mfi_14, adx_14) are NEVER saturated
    to constants and percentage ratios (atr_pct, ema9_ratio, etc.) are comparable in LayerNorm.
    """
    out = np.asarray(arr, dtype=np.float32).copy()
    names = col_names or FEATURE_NAMES
    for j, name in enumerate(names):
        if j >= out.shape[1]:
            break
        if name in ("rsi_14", "stoch_k", "mfi_14"):
            out[:, j] = (out[:, j] - 50.0) / 25.0
        elif name == "williams_r":
            out[:, j] = (out[:, j] + 50.0) / 25.0
        elif name == "cci_20":
            out[:, j] = out[:, j] / 100.0
        elif name == "adx_14":
            out[:, j] = (out[:, j] - 25.0) / 15.0
        elif name in _RATIO_MULT_20:
            out[:, j] = out[:, j] * 20.0
    out = np.clip(out, -10.0, 10.0)
    return np.nan_to_num(out, nan=0.0, posinf=10.0, neginf=-10.0)


def build_sequences(
    df: pd.DataFrame,
    features: list[str] | None = None,
    window: int = SEQUENCE_LENGTH,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    Build 3D sequence tensors for LSTM/Transformer from feature DataFrame.
    Supports both training mode (with 'target') and inference mode (without 'target').

    Returns:
        X_seq: (N, window, n_features) float32 array
        y: (N,) int64 array of targets (or zeros if in inference mode)
        indices: (N,) row indices in the cleaned DataFrame
    """
    if features is None:
        features = FEATURE_NAMES

    valid_cols = [f for f in features if f in df.columns]
    has_target = "target" in df.columns

    needed = valid_cols + (["target"] if has_target else [])
    df_clean = df[needed].dropna(subset=valid_cols)

    n = len(df_clean)
    if n < window:
        return (
            np.empty((0, window, len(valid_cols)), dtype=np.float32),
            np.empty(0, dtype=np.int64),
            np.empty(0),
        )

    feat_arr = normalize_feature_matrix(df_clean[valid_cols].values.astype(np.float32), valid_cols)
    target_arr = df_clean["target"].values.astype(np.int64) if has_target else np.zeros(n, dtype=np.int64)

    X_seq, y_seq, idx_seq = [], [], []
    for i in range(window, n + 1 if not has_target else n):
        X_seq.append(feat_arr[i - window:i])
        y_seq.append(target_arr[i - 1] if not has_target else target_arr[i])
        idx_seq.append(i - 1 if not has_target else i)

    return (
        np.array(X_seq, dtype=np.float32),
        np.array(y_seq, dtype=np.int64),
        np.array(idx_seq),
    )


def build_latest_sequence(
    df: pd.DataFrame,
    features: list[str] | None = None,
    window: int = SEQUENCE_LENGTH,
) -> np.ndarray | None:
    """
    Fast O(1) slice extracting only the single latest (window, n_features) tensor
    for real-time inference without iterating all historical sequence windows.
    """
    if features is None:
        features = FEATURE_NAMES

    valid_cols = [f for f in features if f in df.columns]
    df_clean = df[valid_cols].dropna(subset=valid_cols)
    if len(df_clean) < window:
        return None

    feat_arr = normalize_feature_matrix(df_clean[valid_cols].iloc[-window:].values.astype(np.float32), valid_cols)
    return feat_arr


def build_tabular_features(
    df: pd.DataFrame,
    features: list[str] | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """
    Build flat feature matrix for LightGBM from feature DataFrame.

    Returns:
        X: (N, n_features) float32 array
        y: (N,) int64 array of targets
    """
    if features is None:
        features = FEATURE_NAMES

    valid_cols = [f for f in features if f in df.columns]
    needed = valid_cols + ["target"]
    df_clean = df[needed].dropna()

    X = normalize_feature_matrix(df_clean[valid_cols].values.astype(np.float32), valid_cols)
    y = df_clean["target"].values.astype(np.int64)
    return X, y
