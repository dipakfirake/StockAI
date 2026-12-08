"""
Module 3: Category #2 — Intraday Dual-Regime ML Engine (`5m` / `15m`).

Intraday behaves across two distinct regimes requiring separate sub-category models:
  1. TREND_BURST (`lgb_intraday_trend.txt`): Vigorous high-RVOL / ADX >= 20 / ORB expansion bursts.
  2. STEADY_REVERSION (`lgb_intraday_reversion.txt`): Steady range / VWAP mean-reversion pullbacks.

Restricted strictly to high-liquidity NSE / F&O equities (~200 eligible symbols) to prevent
illiquid spread slippage, using Walk-Forward Two-Step Risk-Reduction Ratchet targets (1.0R / 2.2R / 2.8R).
"""

from __future__ import annotations

import os
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Tuple

import lightgbm as lgb
import numpy as np
import pandas as pd

from backend.core.logging_config import get_logger
from backend.core.market_hours import IST_TZ

logger = get_logger(__name__)

MODEL_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "models"))
INTRADAY_TREND_PATH = os.path.join(MODEL_DIR, "lgb_intraday_trend.txt")
INTRADAY_REVERSION_PATH = os.path.join(MODEL_DIR, "lgb_intraday_reversion.txt")

INTRADAY_FEATURES: List[str] = [
    "ret_1bar",
    "ret_4bar",
    "ret_12bar",
    "vwap_zscore",
    "ema9_dist",
    "ema21_dist",
    "rsi_14",
    "adx_14",
    "rvol_20",
    "orb_pos",
    "atr_pct_15m",
    "candle_body_ratio",
    "range_pos",
    "session_progress",
]

# Top Liquid F&O / Nifty-200 Intraday Eligible Equities (tight bid-ask spreads)
INTRADAY_ELIGIBLE_UNIVERSE: List[str] = [
    "RELIANCE.NS", "TCS.NS", "HDFCBANK.NS", "ICICIBANK.NS", "INFY.NS", "SBIN.NS",
    "AXISBANK.NS", "KOTAKBANK.NS", "BAJFINANCE.NS", "BHARTIARTL.NS", "LT.NS",
    "MARUTI.NS", "M&M.NS", "SUNPHARMA.NS", "DIVISLAB.NS", "HCLTECH.NS",
    "WIPRO.NS", "TECHM.NS", "ITC.NS", "HINDUNILVR.NS", "TITAN.NS",
    "ASIANPAINT.NS", "TATASTEEL.NS", "JSWSTEEL.NS", "ONGC.NS", "NTPC.NS",
    "POWERGRID.NS", "HAL.NS", "BEL.NS", "TRENT.NS", "DIXON.NS", "POLYCAB.NS",
    "CDSL.NS", "BSE.NS", "FEDERALBNK.NS", "INDIGO.NS", "CHOLAFIN.NS",
    "DRREDDY.NS", "CIPLA.NS", "ADANIPORTS.NS",
]


def extract_intraday_feature_frame(df15: pd.DataFrame) -> pd.DataFrame:
    """
    Compute purely causal 15m microstructure features grouped per IST trading day.
    Input DataFrame requires columns ['open', 'high', 'low', 'close', 'volume'] and UTC/aware timestamp index or column.
    """
    d = df15.copy()
    cols = {c.lower(): c for c in d.columns}
    if "timestamp" in cols:
        ts = pd.to_datetime(d[cols["timestamp"]], utc=True, errors="coerce")
        d = d.assign(_ts=ts).dropna(subset=["_ts"]).sort_values("_ts")
        ts_ist = d["_ts"].dt.tz_convert(IST_TZ)
    else:
        idx_dt = pd.to_datetime(d.index, utc=True, errors="coerce")
        d = d.assign(_ts=idx_dt).dropna(subset=["_ts"]).sort_values("_ts")
        ts_ist = d["_ts"].dt.tz_convert(IST_TZ)

    d["date_ist"] = ts_ist.dt.date
    mins_since_open = (ts_ist.dt.hour * 60 + ts_ist.dt.minute) - (9 * 60 + 15)
    d["session_progress"] = np.clip(mins_since_open / 375.0, 0.0, 1.0)

    o = d[cols["open"]].to_numpy(dtype=np.float64)
    h = d[cols["high"]].to_numpy(dtype=np.float64)
    l = d[cols["low"]].to_numpy(dtype=np.float64)
    c = d[cols["close"]].to_numpy(dtype=np.float64)
    v = np.maximum(0.0, d[cols["volume"]].to_numpy(dtype=np.float64))

    c_ser = pd.Series(c, index=d.index)
    v_ser = pd.Series(v, index=d.index)
    typ = (h + l + c) / 3.0
    d["_pv"] = typ * v
    d["_v"] = v
    cum_pv = d.groupby("date_ist")["_pv"].cumsum()
    cum_v = d.groupby("date_ist")["_v"].cumsum().replace(0, np.nan)
    vwap = (cum_pv / cum_v).fillna(c_ser).to_numpy(dtype=np.float64)

    # Strictly causal cumulative 2-bar (30m) Opening Range:
    # Bar 0 sees only Bar 0 High/Low; Bar >= 1 locks the cumulative 2-bar opening range cleanly.
    d["_bar_rank"] = d.groupby("date_ist").cumcount()
    d["_cum_hi"] = d.groupby("date_ist")[cols["high"]].cummax()
    d["_cum_lo"] = d.groupby("date_ist")[cols["low"]].cummin()
    orb_hi = (
        d["_cum_hi"].where(d["_bar_rank"] <= 1).groupby(d["date_ist"]).ffill()
        .fillna(c_ser).to_numpy(dtype=np.float64)
    )
    orb_lo = (
        d["_cum_lo"].where(d["_bar_rank"] <= 1).groupby(d["date_ist"]).ffill()
        .fillna(c_ser).to_numpy(dtype=np.float64)
    )
    orb_mid = (orb_hi + orb_lo) * 0.5
    orb_span = np.maximum(c * 0.002, orb_hi - orb_lo)

    prev_c = np.roll(c, 1)
    prev_c[0] = c[0]
    tr = np.maximum(h - l, np.maximum(np.abs(h - prev_c), np.abs(l - prev_c)))
    atr14 = pd.Series(tr, index=d.index).rolling(14, min_periods=1).mean().to_numpy(dtype=np.float64)

    ema9 = c_ser.ewm(span=9, adjust=False).mean().to_numpy(dtype=np.float64)
    ema21 = c_ser.ewm(span=21, adjust=False).mean().to_numpy(dtype=np.float64)

    delta = c_ser.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    rsi14 = (100.0 - (100.0 / (1.0 + (gain / loss.replace(0, np.nan))))).fillna(50.0).to_numpy(dtype=np.float64)

    up, down = pd.Series(h, index=d.index).diff(), -pd.Series(l, index=d.index).diff()
    plus_dm = np.where((up > down) & (up > 0), up, 0.0)
    minus_dm = np.where((down > up) & (down > 0), down, 0.0)
    atr_ewm = pd.Series(tr, index=d.index).ewm(alpha=1 / 14, min_periods=14, adjust=False).mean().replace(0, np.nan)
    pdi = 100.0 * pd.Series(plus_dm, index=d.index).ewm(alpha=1 / 14, min_periods=14, adjust=False).mean() / atr_ewm
    mdi = 100.0 * pd.Series(minus_dm, index=d.index).ewm(alpha=1 / 14, min_periods=14, adjust=False).mean() / atr_ewm
    dx = (100.0 * np.abs(pdi - mdi) / (pdi + mdi).replace(0, np.nan)).fillna(0.0)
    adx14 = dx.ewm(alpha=1 / 14, min_periods=14, adjust=False).mean().fillna(18.0).to_numpy(dtype=np.float64)

    avg_vol20 = v_ser.rolling(20, min_periods=1).mean().shift(1).replace(0, np.nan).fillna(v_ser.mean() or 1.0).to_numpy(dtype=np.float64)
    bar_span = np.maximum(1e-6, h - l)

    out = pd.DataFrame(
        {
            "ret_1bar": np.clip(c_ser.pct_change(1).fillna(0.0).to_numpy(), -0.08, 0.08),
            "ret_4bar": np.clip(c_ser.pct_change(4).fillna(0.0).to_numpy(), -0.12, 0.12),
            "ret_12bar": np.clip(c_ser.pct_change(12).fillna(0.0).to_numpy(), -0.18, 0.18),
            "vwap_zscore": np.clip((c - vwap) / np.maximum(atr14, c * 0.002), -5.0, 5.0),
            "ema9_dist": np.clip((c - ema9) / np.maximum(c, 1e-6), -0.08, 0.08),
            "ema21_dist": np.clip((c - ema21) / np.maximum(c, 1e-6), -0.10, 0.10),
            "rsi_14": rsi14,
            "adx_14": adx14,
            "rvol_20": np.clip(v / np.maximum(avg_vol20, 1.0), 0.0, 8.0),
            "orb_pos": np.clip((c - orb_mid) / orb_span, -4.0, 4.0),
            "atr_pct_15m": np.clip(atr14 / np.maximum(c, 1e-6), 0.0, 0.08),
            "candle_body_ratio": np.clip((c - o) / bar_span, -1.0, 1.0),
            "range_pos": np.clip((c - l) / bar_span, 0.0, 1.0),
            "session_progress": d["session_progress"].to_numpy(dtype=np.float64),
            "open": o,
            "high": h,
            "low": l,
            "close": c,
            "vwap": vwap,
            "atr14": atr14,
            "ema9": ema9,
            "ema21": ema21,
            "date_ist": d["date_ist"].to_numpy(),
        },
        index=d.index,
    )
    return out


class IntradayEngineService:
    """Dual-regime Intraday Predictor & Screener Engine."""

    def __init__(self):
        self.models: Dict[str, lgb.Booster] = {}
        self.reload()

    def reload(self) -> None:
        self.models = {}
        for key, path in (("trend", INTRADAY_TREND_PATH), ("reversion", INTRADAY_REVERSION_PATH)):
            if os.path.exists(path):
                try:
                    self.models[key] = lgb.Booster(model_file=path)
                    logger.info("Loaded intraday %s model from %s", key, os.path.basename(path))
                except Exception as exc:
                    logger.warning("Could not load intraday %s model: %s", key, exc)

    @staticmethod
    def classify_behavioral_regime(row: pd.Series) -> str:
        """Detect whether the symbol is behaving Vigorous (TREND_BURST) or Steady (STEADY_REVERSION)."""
        adx = float(row.get("adx_14", 18.0))
        rvol = float(row.get("rvol_20", 1.0))
        orb_pos = abs(float(row.get("orb_pos", 0.0)))
        if adx >= 20.0 or rvol >= 1.45 or orb_pos >= 0.85:
            return "TREND_BURST"
        return "STEADY_REVERSION"

    def analyze_intraday_symbol(self, symbol: str, candles_15m: List[dict]) -> Optional[Dict[str, Any]]:
        if not candles_15m or len(candles_15m) < 20:
            return None

        df = pd.DataFrame(candles_15m)
        feat_df = extract_intraday_feature_frame(df)
        if feat_df.empty:
            return None

        latest = feat_df.iloc[-1]
        regime = self.classify_behavioral_regime(latest)
        model_key = "trend" if regime == "TREND_BURST" else "reversion"
        model = self.models.get(model_key) or self.models.get("trend") or self.models.get("reversion")

        X = np.asarray([latest[INTRADAY_FEATURES].to_numpy(dtype=np.float32)], dtype=np.float32)
        if model is not None:
            raw_prob = float(np.clip(model.predict(X)[0], 0.02, 0.98))
            model_used = os.path.basename(INTRADAY_TREND_PATH if model_key == "trend" else INTRADAY_REVERSION_PATH)
        else:
            raw_prob = 0.50
            model_used = "intraday_math_fallback"

        # Blend model edge (expanding L2 shrinkage cleanly around 0.50) with microstructure momentum
        vwap_sig = float(np.clip(latest["vwap_zscore"] * 0.04, -0.07, 0.07))
        ema_sig = 0.04 if latest["ema9_dist"] > latest["ema21_dist"] else (-0.04 if latest["ema9_dist"] < latest["ema21_dist"] else 0.0)
        orb_sig = float(np.clip(latest["orb_pos"] * 0.03, -0.05, 0.05))
        cal_model = 0.50 + 1.45 * (raw_prob - 0.50)
        prob_up = float(np.clip(0.70 * cal_model + 0.30 * (0.50 + vwap_sig + ema_sig + orb_sig), 0.05, 0.95))

        price = float(latest["close"])
        atr = max(float(latest["atr14"]), price * 0.0035)
        recent_low = float(feat_df["low"].iloc[-7:].min()) * 0.9985
        recent_high = float(feat_df["high"].iloc[-7:].max()) * 1.0015

        action = "HOLD"
        stop_loss = round(max(0.05, min(price * 0.995, max(recent_low, price - min(1.35 * atr, price * 0.009)))), 2)
        watch_note = "Range consolidation — wait for ORB/VWAP break above target or below stop"

        if prob_up >= 0.535 and (latest["ema9_dist"] >= latest["ema21_dist"] * 0.997 or latest["orb_pos"] >= 0.35) and 38.0 <= latest["rsi_14"] <= 70.0:
            action = "BUY"
            stop_loss = round(max(0.05, min(price * 0.996, max(recent_low, price - min(1.5 * atr, price * 0.012)))), 2)
            watch_note = f"{regime} bullish momentum above VWAP / ORB"
        elif prob_up <= 0.465 and (latest["ema9_dist"] <= latest["ema21_dist"] * 1.003 or latest["orb_pos"] <= -0.35) and 30.0 <= latest["rsi_14"] <= 62.0:
            action = "SELL"
            stop_loss = round(max(price * 1.004, min(recent_high, price + min(1.5 * atr, price * 0.012))), 2)
            watch_note = f"{regime} bearish breakdown below VWAP / EMA21"

        risk = abs(price - stop_loss)
        if action in ("BUY", "SELL") and not (0.002 <= (risk / max(price, 1e-6)) <= 0.015):
            action = "HOLD"
            stop_loss = round(max(0.05, price - min(max(atr, price * 0.005), price * 0.010)), 2)
            watch_note = "Spread risk outside 0.2%-1.5% intraday guardrail — wait for tighter pullback"

        now_ist = datetime.now(IST_TZ)
        is_market_open = now_ist.weekday() < 5 and (9 * 60 + 15) <= (now_ist.hour * 60 + now_ist.minute) <= (15 * 60 + 30)
        session_mode = "LIVE_INTRADAY" if is_market_open else "NEXT_SESSION_PREP"

        sign = 1.0 if action != "SELL" else -1.0
        eff_risk = max(abs(price - stop_loss), price * 0.005)
        t1 = round(max(0.05, price + sign * 1.0 * eff_risk), 2)
        t2 = round(max(0.05, price + sign * 2.2 * eff_risk), 2)
        t3 = round(max(0.05, price + sign * 2.8 * eff_risk), 2)

        return {
            "symbol": symbol,
            "category": "INTRADAY",
            "behavioral_regime": regime,
            "session_mode": session_mode,
            "model_used": model_used,
            "active_model": model_used,
            "action": action,
            "prob_bullish": round(prob_up, 4),
            "confidence": round(max(prob_up, 1.0 - prob_up) * 100.0, 1),
            "watch_note": watch_note,
            "current_price": round(price, 2),
            "vwap": round(float(latest["vwap"]), 2),
            "rsi_14": round(float(latest["rsi_14"]), 1),
            "adx_14": round(float(latest["adx_14"]), 1),
            "rvol": round(float(latest["rvol_20"]), 2),
            "trade_plan": {
                "entry_price": round(price, 2),
                "stop_loss": round(stop_loss, 2),
                "target_1": t1,
                "target_2": t2,
                "target_3": t3,
                "ratchet_strategy": "Two-Step Risk Reduction (-0.35R @ T1 -> BE+0.2% @ 1.5R -> T2/T3 Runner)",
                "square_off": "15:20 IST",
            },
        }


intraday_engine = IntradayEngineService()
