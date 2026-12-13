"""
Module 4: Category #3 — Dedicated Futures Engine (Index Futures vs Stock Futures OI/Basis).

Behaves vigorously compared to Cash Equities; restricted strictly to high-liquidity NSE F&O
underlyings + Index Futures (`NIFTY`, `BANKNIFTY`, `FINNIFTY`, `MIDCPNIFTY`), featuring:
  - Basis & Annualized Cost of Carry (CoC %)
  - 4-Quadrant Institutional OI Buildup (Long Buildup, Short Covering, Short Buildup, Long Unwinding)
  - Rollover % near expiry & NSE MWPL >= 95% F&O Ban Guardrail
  - SPAN/Exposure Margin & Overnight MTM Crash Reserve Risk Advisor
  - Separate LightGBM models (`lgb_futures_index.txt` vs `lgb_futures_stock.txt`)
"""

from __future__ import annotations

import csv
import io
import math
import os
from typing import Any, Dict, List, Optional

import lightgbm as lgb
import numpy as np
import pandas as pd

from backend.core.logging_config import get_logger

logger = get_logger(__name__)

MODEL_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "models"))
FUTURES_INDEX_PATH = os.path.join(MODEL_DIR, "lgb_futures_index.txt")
FUTURES_STOCK_PATH = os.path.join(MODEL_DIR, "lgb_futures_stock.txt")

INDEX_FUTURES_UNIVERSE: List[str] = ["^NSEI", "^NSEBANK", "^CNXIT", "^CNXAUTO"]

STOCK_FUTURES_UNIVERSE: List[str] = [
    "RELIANCE.NS", "HDFCBANK.NS", "ICICIBANK.NS", "SBIN.NS", "INFY.NS", "TCS.NS",
    "AXISBANK.NS", "KOTAKBANK.NS", "BAJFINANCE.NS", "BHARTIARTL.NS", "MARUTI.NS",
    "M&M.NS", "LT.NS", "SUNPHARMA.NS", "TMPV.NS", "TATASTEEL.NS", "JSWSTEEL.NS",
    "HINDALCO.NS", "ONGC.NS", "NTPC.NS", "BEL.NS", "HAL.NS", "TRENT.NS",
    "DIXON.NS", "POLYCAB.NS", "CDSL.NS", "BSE.NS", "INDIGO.NS", "DRREDDY.NS",
    "ASIANPAINT.NS", "WIPRO.NS", "HCLTECH.NS", "ULTRACEMCO.NS", "DLF.NS", "CHOLAFIN.NS",
]

LOT_SIZE_ESTIMATES: Dict[str, int] = {
    "^NSEI": 75,
    "^NSEBANK": 30,
    "^CNXIT": 100,
    "^CNXAUTO": 50,
    "RELIANCE.NS": 500,
    "TCS.NS": 175,
    "HDFCBANK.NS": 550,
    "ICICIBANK.NS": 700,
    "INFY.NS": 400,
    "SBIN.NS": 750,
    "MARUTI.NS": 50,
    "BAJFINANCE.NS": 125,
}

FUTURES_FEATURES: List[str] = [
    "ret_1d",
    "ret_3d",
    "ret_5d",
    "ret_10d",
    "ema9_dist",
    "ema21_dist",
    "ema50_dist",
    "rsi_14",
    "adx_14",
    "atr_pct",
    "vol_ratio",
    "basis_pct",
    "oi_pressure",
    "vix_level",
]


def classify_oi_quadrant(price_change_pct: float, oi_change_pct: float) -> str:
    """Classify Futures 4-Quadrant OI Regime cleanly."""
    if price_change_pct >= 0 and oi_change_pct > 0:
        return "LONG_BUILDUP"
    if price_change_pct > 0 and oi_change_pct < 0:
        return "SHORT_COVERING"
    if price_change_pct < 0 and oi_change_pct > 0:
        return "SHORT_BUILDUP"
    if price_change_pct < 0 and oi_change_pct < 0:
        return "LONG_UNWINDING"
    return "NEUTRAL_OI"


def compute_futures_metrics(
    *,
    spot_price: float,
    futures_price: Optional[float] = None,
    days_to_expiry: int = 15,
    near_oi: Optional[float] = None,
    next_oi: Optional[float] = None,
    oi_change_pct: float = 0.0,
    oi_3d_pct: Optional[float] = None,
    oi_5d_pct: Optional[float] = None,
    oi_intensity_ratio: Optional[float] = None,
    rollover_spread: Optional[float] = None,
    price_change_pct: float = 0.0,
    mwpl_used_pct: float = 0.0,
    tbill_yield_pct: float = 6.75,
    expected_dividends_rs: float = 0.0,
    futures_change_pct: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Compute Futures Basis, Annualized Cost-of-Carry vs RBI T-Bill Spread (`U-175`),
    Dividend-Adjusted Fair Value & Arb Flag (`U-180`), Spot-Futures Lead-Lag (`U-178`),
    Calendar Spread Yield (`U-183`), Expiry-Week Rollover % (`U-177`), OI Quadrant (`U-176`),
    and MWPL ban status.
    """
    s = max(0.01, float(spot_price or 0.0))
    dte = max(1, int(days_to_expiry or 15))
    div_pv = max(0.0, min(float(expected_dividends_rs or 0.0), s * 0.25))
    rate_dec = float(tbill_yield_pct or 6.75) / 100.0
    fair_fut = round(max(0.05, (s - div_pv) * (1.0 + rate_dec * (dte / 365.0))), 2)

    # Risk-free benchmark fallback if live/DB futures price omitted
    fut = float(futures_price) if (futures_price and futures_price > 0) else fair_fut

    basis = fut - s
    basis_pct = (basis / s) * 100.0
    coc_annual_pct = ((fut - s + div_pv) / s) * (365.0 / dte) * 100.0
    spread_vs_tbill = round(coc_annual_pct - float(tbill_yield_pct or 6.75), 2)
    if spread_vs_tbill >= 4.25:
        basis_regime = "FROTHY_PREMIUM"
    elif spread_vs_tbill <= -2.0 or coc_annual_pct < 2.0:
        basis_regime = "DISCOUNT_HEDGE"
    else:
        basis_regime = "CARRY_PARITY"

    basis_vs_fair_pts = round(fut - fair_fut, 2)
    basis_vs_fair_pct = round((basis_vs_fair_pts / s) * 100.0, 3)
    if basis_vs_fair_pct >= 0.45:
        arbitrage_flag = "CASH_FUTURES_PREMIUM_ARB"
    elif basis_vs_fair_pct <= -0.45:
        arbitrage_flag = "REVERSE_ARB_DISCOUNT"
    else:
        arbitrage_flag = "FAIR_VALUE"

    # Spot-Futures Lead-Lag divergence (`U-178`)
    fut_chg = float(futures_change_pct) if futures_change_pct is not None else float(price_change_pct)
    lead_lag_score = round((fut_chg - float(price_change_pct)) + (basis_vs_fair_pct * 0.5), 2)
    lead_lag_signal = (
        "FUTURES_LEADING_BREAKOUT"
        if (lead_lag_score >= 0.35 and oi_change_pct > 1.0)
        else ("FUTURES_LEADING_BREAKDOWN" if (lead_lag_score <= -0.35 and oi_change_pct > 1.0) else "IN_SYNC")
    )

    # Near-vs-Next Calendar Spread Analyzer (`U-183`)
    ann_calendar_yield_pct = None
    calendar_spread_signal = "NEUTRAL"
    if rollover_spread is not None and fut > 0:
        ann_calendar_yield_pct = round((float(rollover_spread) / fut) * (365.0 / 30.0) * 100.0, 2)
        if ann_calendar_yield_pct >= 10.5:
            calendar_spread_signal = "RICH_CARRY_SELL_NEAR_BUY_FAR_REVIEW"
        elif ann_calendar_yield_pct <= 2.5 and rollover_spread != 0.0:
            calendar_spread_signal = "COMPRESSED_CALENDAR_BUY_SPREAD"

    quadrant = classify_oi_quadrant(price_change_pct, oi_change_pct)

    rollover_pct = None
    if near_oi is not None and next_oi is not None and (near_oi + next_oi) > 0:
        rollover_pct = round((float(next_oi) / float(near_oi + next_oi)) * 100.0, 2)

    rollover_signal = "NORMAL"
    if rollover_pct is not None and dte <= 5:
        if rollover_pct >= 55.0:
            rollover_signal = "STRONG_ROLLOVER"
        elif rollover_pct < 35.0:
            rollover_signal = "WEAK_ROLLOVER"

    ban_active = float(mwpl_used_pct or 0.0) >= 95.0
    near_ban = 80.0 <= float(mwpl_used_pct or 0.0) < 95.0

    return {
        "spot_price": round(s, 2),
        "futures_price": round(fut, 2),
        "fair_futures_price": fair_fut,
        "expected_dividends_rs": round(div_pv, 2),
        "basis_vs_fair_pts": basis_vs_fair_pts,
        "basis_vs_fair_pct": basis_vs_fair_pct,
        "arbitrage_flag": arbitrage_flag,
        "days_to_expiry": dte,
        "basis_points": round(basis, 2),
        "basis_pct": round(basis_pct, 3),
        "cost_of_carry_annual_pct": round(coc_annual_pct, 2),
        "cost_of_carry_vs_tbill_pct": spread_vs_tbill,
        "basis_regime": basis_regime,
        "oi_quadrant": quadrant,
        "oi_change_pct": round(float(oi_change_pct), 2),
        "oi_3d_pct": round(float(oi_3d_pct), 2) if oi_3d_pct is not None else round(float(oi_change_pct), 2),
        "oi_5d_pct": round(float(oi_5d_pct), 2) if oi_5d_pct is not None else round(float(oi_change_pct), 2),
        "oi_intensity_ratio": round(float(oi_intensity_ratio), 2) if oi_intensity_ratio is not None else 1.0,
        "lead_lag_score": lead_lag_score,
        "lead_lag_signal": lead_lag_signal,
        "rollover_pct": rollover_pct,
        "rollover_spread": round(float(rollover_spread), 2) if rollover_spread is not None else None,
        "annualized_calendar_yield_pct": ann_calendar_yield_pct,
        "calendar_spread_signal": calendar_spread_signal,
        "rollover_signal": rollover_signal,
        "is_expiry_week": dte <= 5,
        "mwpl_used_pct": round(float(mwpl_used_pct or 0.0), 1),
        "fno_ban_active": ban_active,
        "mwpl_warning": near_ban or ban_active,
    }


def compute_futures_risk_advisor(
    *,
    symbol: str,
    futures_price: float,
    atr_pct: float,
    is_index: bool,
    ban_active: bool,
    portfolio_capital_inr: float = 500_000.0,
) -> Dict[str, Any]:
    """SPAN/Exposure margin estimate + 1.5%-risk volatility lot sizing + Tail MTM Reserve (`U-181`)."""
    from backend.services.expiry_calendar import get_lot_size
    lot_size = get_lot_size(symbol, spot_price=futures_price)
    contract_notional = futures_price * lot_size
    margin_pct = 16.0 if is_index else (22.0 if atr_pct < 0.025 else 28.0)
    est_margin_inr = round(contract_notional * (margin_pct / 100.0), 0)
    stress_shock_pct = 6.0 if is_index else 12.0  # Tail overnight gap move under macro/COVID shock
    mtm_crash_reserve_inr = round(contract_notional * (stress_shock_pct / 100.0), 0)

    # Volatility-scaled max lots under 1.5% capital risk cap (`U-181`)
    risk_budget_inr = max(2500.0, float(portfolio_capital_inr or 500_000.0) * 0.015)
    est_sl_rupees_per_lot = max(1.0, contract_notional * max(0.01, min(0.035, atr_pct * 1.35)))
    recommended_max_lots = max(0, int(risk_budget_inr // est_sl_rupees_per_lot))

    return {
        "lot_size": lot_size,
        "contract_notional_inr": round(contract_notional, 0),
        "estimated_margin_pct": margin_pct,
        "estimated_margin_inr": est_margin_inr,
        "tail_gap_stress_pct": stress_shock_pct,
        "recommended_mtm_buffer_inr": mtm_crash_reserve_inr,
        "recommended_max_lots_1_5pct_risk": recommended_max_lots,
        "far_month_liquidity_warning": "Avoid illiquid Month+2 far contracts for active execution.",
        "verdict": "BLOCKED_FNO_BAN" if ban_active else ("HIGH_MARGIN_CAUTION" if atr_pct >= 0.032 else "CLEAR"),
    }


def parse_nse_fo_bhavcopy_csv(csv_text: str) -> Dict[str, Dict[str, Any]]:
    """
    Parse official NSE UDiFF F&O Bhavcopy CSV rows (FUTIDX / FUTSTK) cleanly into per-symbol
    Futures settlement price, Open Interest, and Change-in-OI metrics.
    """
    out: Dict[str, Dict[str, Any]] = {}
    if not csv_text:
        return out
    reader = csv.DictReader(io.StringIO(csv_text))
    for row in reader:
        inst = (row.get("FinInstrmTp") or row.get("INSTRUMENT") or "").strip().upper()
        if inst not in ("FUTIDX", "FUTSTK", "IDF", "STF"):
            continue
        sym_raw = (row.get("TckrSymb") or row.get("SYMBOL") or "").strip().upper()
        if not sym_raw:
            continue
        cls_px = float(row.get("ClsPric") or row.get("CLOSE") or row.get("SttlmPric") or 0.0)
        oi = float(row.get("OpnIntrst") or row.get("OPEN_INT") or 0.0)
        chg_oi = float(row.get("ChngInOpnIntrst") or row.get("CHG_IN_OI") or 0.0)
        prev_oi = max(1.0, oi - chg_oi)
        oi_chg_pct = (chg_oi / prev_oi) * 100.0 if prev_oi > 0 else 0.0
        # Keep near-month (highest OI) contract cleanly
        if sym_raw not in out or oi > out[sym_raw].get("oi", 0.0):
            out[sym_raw] = {
                "symbol": sym_raw,
                "instrument": inst,
                "futures_price": round(cls_px, 2),
                "oi": oi,
                "chg_oi": chg_oi,
                "oi_change_pct": round(oi_chg_pct, 2),
            }
    return out


def extract_futures_features(candles: List[dict], basis_pct: float = 0.25, oi_change_pct: float = 0.0, vix_level: float = 15.0) -> Optional[pd.DataFrame]:
    """Compute causal 14-feature vector for Futures directional continuation/squeeze models."""
    if not candles or len(candles) < 55:
        return None
    df = pd.DataFrame(candles)
    cols = {c.lower(): c for c in df.columns}
    o = df[cols["open"]].to_numpy(dtype=np.float64)
    h = df[cols["high"]].to_numpy(dtype=np.float64)
    l = df[cols["low"]].to_numpy(dtype=np.float64)
    c = df[cols["close"]].to_numpy(dtype=np.float64)
    v = np.maximum(1.0, df[cols["volume"]].to_numpy(dtype=np.float64))

    c_ser = pd.Series(c)
    v_ser = pd.Series(v)
    prev_c = np.roll(c, 1)
    prev_c[0] = c[0]
    tr = np.maximum(h - l, np.maximum(np.abs(h - prev_c), np.abs(l - prev_c)))
    atr14 = pd.Series(tr).rolling(14, min_periods=1).mean().to_numpy(dtype=np.float64)
    ema9 = c_ser.ewm(span=9, adjust=False).mean().to_numpy(dtype=np.float64)
    ema21 = c_ser.ewm(span=21, adjust=False).mean().to_numpy(dtype=np.float64)
    ema50 = c_ser.ewm(span=50, adjust=False).mean().to_numpy(dtype=np.float64)

    delta = c_ser.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    rsi14 = (100.0 - (100.0 / (1.0 + (gain / loss.replace(0, np.nan))))).fillna(50.0).to_numpy(dtype=np.float64)

    up, down = pd.Series(h).diff(), -pd.Series(l).diff()
    pdm = np.where((up > down) & (up > 0), up, 0.0)
    mdm = np.where((down > up) & (down > 0), down, 0.0)
    atrw = pd.Series(tr).ewm(alpha=1 / 14, min_periods=14, adjust=False).mean().replace(0, np.nan)
    pdi = 100.0 * pd.Series(pdm).ewm(alpha=1 / 14, min_periods=14, adjust=False).mean() / atrw
    mdi = 100.0 * pd.Series(mdm).ewm(alpha=1 / 14, min_periods=14, adjust=False).mean() / atrw
    dx = (100.0 * np.abs(pdi - mdi) / (pdi + mdi).replace(0, np.nan)).fillna(0.0)
    adx14 = dx.ewm(alpha=1 / 14, min_periods=14, adjust=False).mean().fillna(20.0).to_numpy(dtype=np.float64)

    avg_vol20 = v_ser.rolling(20, min_periods=1).mean().shift(1).replace(0, np.nan).fillna(v_ser.mean() or 1.0).to_numpy(dtype=np.float64)
    # Historical causal OI-pressure proxy when live OI history isn't present in bar table
    oi_pressure_proxy = np.sign(c_ser.pct_change(1).fillna(0.0).to_numpy()) * np.clip(v / np.maximum(avg_vol20, 1.0), 0.2, 4.0)
    if oi_change_pct != 0.0:
        oi_pressure_proxy[-1] = float(np.clip(oi_change_pct / 5.0, -4.0, 4.0))

    return pd.DataFrame({
        "ret_1d": np.clip(c_ser.pct_change(1).fillna(0.0).to_numpy(), -0.15, 0.15),
        "ret_3d": np.clip(c_ser.pct_change(3).fillna(0.0).to_numpy(), -0.25, 0.25),
        "ret_5d": np.clip(c_ser.pct_change(5).fillna(0.0).to_numpy(), -0.30, 0.30),
        "ret_10d": np.clip(c_ser.pct_change(10).fillna(0.0).to_numpy(), -0.40, 0.40),
        "ema9_dist": np.clip((c - ema9) / np.maximum(c, 1e-6), -0.15, 0.15),
        "ema21_dist": np.clip((c - ema21) / np.maximum(c, 1e-6), -0.20, 0.20),
        "ema50_dist": np.clip((c - ema50) / np.maximum(c, 1e-6), -0.30, 0.30),
        "rsi_14": rsi14,
        "adx_14": adx14,
        "atr_pct": np.clip(atr14 / np.maximum(c, 1e-6), 0.0, 0.15),
        "vol_ratio": np.clip(v / np.maximum(avg_vol20, 1.0), 0.0, 8.0),
        "basis_pct": np.full(len(c), float(np.clip(basis_pct, -3.0, 3.0)), dtype=np.float64),
        "oi_pressure": oi_pressure_proxy,
        "vix_level": np.full(len(c), float(vix_level), dtype=np.float64),
        "close": c,
        "high": h,
        "low": l,
        "atr14": atr14,
    })


class FuturesEngineService:
    """Category #3 Futures Analytics, Leveraged Trend Model & MWPL Safety Service."""

    def __init__(self):
        self.models: Dict[str, lgb.Booster] = {}
        self.reload()

    def reload(self) -> None:
        self.models = {}
        for key, path in (("index", FUTURES_INDEX_PATH), ("stock", FUTURES_STOCK_PATH)):
            if os.path.exists(path):
                try:
                    self.models[key] = lgb.Booster(model_file=path)
                    logger.info("Loaded futures %s model (%s)", key, os.path.basename(path))
                except Exception as exc:
                    logger.warning("Failed loading futures %s model: %s", key, exc)

    def analyze_futures_contract(
        self,
        *,
        symbol: str,
        candles: List[dict],
        spot_price: Optional[float] = None,
        futures_price: Optional[float] = None,
        days_to_expiry: int = 15,
        near_oi: Optional[float] = None,
        next_oi: Optional[float] = None,
        oi_change_pct: float = 0.0,
        oi_3d_pct: Optional[float] = None,
        oi_5d_pct: Optional[float] = None,
        oi_intensity_ratio: Optional[float] = None,
        rollover_spread: Optional[float] = None,
        mwpl_used_pct: float = 0.0,
        vix_level: float = 15.0,
        expected_dividends_rs: float = 0.0,
        portfolio_capital_inr: float = 500_000.0,
    ) -> Optional[Dict[str, Any]]:
        is_index = symbol.upper() in {s.upper() for s in INDEX_FUTURES_UNIVERSE} or symbol.startswith("^")
        sub_cat = "INDEX_FUTURES" if is_index else "STOCK_FUTURES"

        if not candles or len(candles) < 55:
            return None
        s_price = float(spot_price or candles[-1].get("close") or 0.0)
        if s_price <= 0:
            return None
        prev_close = float(candles[-2].get("close") or s_price)
        price_chg_pct = ((s_price - prev_close) / prev_close * 100.0) if prev_close > 0 else 0.0

        metrics = compute_futures_metrics(
            spot_price=s_price,
            futures_price=futures_price,
            days_to_expiry=days_to_expiry,
            near_oi=near_oi,
            next_oi=next_oi,
            oi_change_pct=oi_change_pct,
            oi_3d_pct=oi_3d_pct,
            oi_5d_pct=oi_5d_pct,
            oi_intensity_ratio=oi_intensity_ratio,
            rollover_spread=rollover_spread,
            price_change_pct=price_chg_pct,
            mwpl_used_pct=mwpl_used_pct,
            expected_dividends_rs=expected_dividends_rs,
        )

        # Cumulative OI-weighted VWAP (`VWAP-OI`, `U-179`) across last 20 sessions
        tail_20 = candles[-20:]
        c_20 = np.array([float(x.get("close") or s_price) for x in tail_20], dtype=np.float64)
        v_20 = np.array([max(1.0, float(x.get("volume") or 1.0)) for x in tail_20], dtype=np.float64)
        vwap_oi = round(float(np.sum(c_20 * v_20) / max(1.0, float(np.sum(v_20)))), 2)
        trapped_shorts = bool(s_price > vwap_oi * 1.005 and oi_change_pct > 2.0 and metrics["oi_quadrant"] in ("LONG_BUILDUP", "SHORT_COVERING"))
        metrics["vwap_oi"] = vwap_oi
        metrics["vwap_oi_signal"] = "TRAPPED_SHORTS_SQUEEZE_ZONE" if trapped_shorts else ("ABOVE_VWAP_OI" if s_price >= vwap_oi else "BELOW_VWAP_OI")
        fdf = extract_futures_features(
            candles,
            basis_pct=metrics["basis_pct"],
            oi_change_pct=oi_change_pct,
            vix_level=vix_level,
        )
        if fdf is None or fdf.empty:
            return None

        latest = fdf.iloc[-1]
        model_key = "index" if is_index else "stock"
        model = self.models.get(model_key) or self.models.get("stock") or self.models.get("index")
        if model is not None:
            X = np.asarray([latest[FUTURES_FEATURES].to_numpy(dtype=np.float32)], dtype=np.float32)
            raw_prob = float(np.clip(model.predict(X)[0], 0.02, 0.98))
            model_used = os.path.basename(FUTURES_INDEX_PATH if model_key == "index" else FUTURES_STOCK_PATH)
        else:
            raw_prob = 0.50
            model_used = "futures_math_fallback"

        # Blend ML edge (expanding L2 shrinkage around 0.50) with institutional trend/ADX/OI flow
        trend_sig = 0.06 if latest["ema9_dist"] > latest["ema21_dist"] else -0.06
        mom_sig = float(np.clip(latest["ret_5d"] * 0.8, -0.06, 0.06))
        oi_sig = (
            0.05 if metrics["oi_quadrant"] in ("LONG_BUILDUP", "SHORT_COVERING")
            else (-0.05 if metrics["oi_quadrant"] == "SHORT_BUILDUP" else float(np.clip(latest["oi_pressure"] * 0.02, -0.04, 0.04)))
        )
        cal_model = 0.50 + 1.45 * (raw_prob - 0.50)
        prob_up = float(np.clip(0.65 * cal_model + 0.35 * (0.50 + trend_sig + mom_sig + oi_sig), 0.05, 0.95))

        # Provide honest volume-delta flow regime when live F&O Bhavcopy OI wasn't supplied
        if oi_change_pct == 0.0:
            if float(latest["oi_pressure"]) >= 0.75 and latest["ret_1d"] > 0:
                metrics["flow_label"] = "ACCUMULATION_FLOW"
            elif float(latest["oi_pressure"]) <= -0.75 and latest["ret_1d"] < 0:
                metrics["flow_label"] = "DISTRIBUTION_FLOW"
            elif latest["ema9_dist"] < latest["ema21_dist"] and latest["ret_5d"] < -0.015:
                metrics["flow_label"] = "BEARISH_PRESSURE"
            elif latest["ema9_dist"] > latest["ema21_dist"] and latest["ret_5d"] > 0.015:
                metrics["flow_label"] = "BULLISH_PRESSURE"
            else:
                metrics["flow_label"] = "NEUTRAL_FLOW"
        else:
            metrics["flow_label"] = metrics["oi_quadrant"]

        risk_adv = compute_futures_risk_advisor(
            symbol=symbol,
            futures_price=metrics["futures_price"],
            atr_pct=float(latest["atr_pct"]),
            is_index=is_index,
            ban_active=metrics["fno_ban_active"],
            portfolio_capital_inr=portfolio_capital_inr,
        )

        action = "HOLD"
        if not metrics["fno_ban_active"]:
            if prob_up >= 0.535 and metrics["oi_quadrant"] != "SHORT_BUILDUP" and latest["adx_14"] >= 14.0:
                action = "BUY"
            elif prob_up <= 0.465 and metrics["oi_quadrant"] in ("SHORT_BUILDUP", "LONG_UNWINDING", "NEUTRAL_OI") and latest["adx_14"] >= 14.0:
                action = "SELL"

        fut_p = metrics["futures_price"]
        atr_val = max(float(latest["atr14"]), fut_p * 0.008)
        sl_dist = min(fut_p * (0.022 if is_index else 0.032), 1.35 * atr_val)
        sign = 1.0 if action == "BUY" else (-1.0 if action == "SELL" else 1.0)
        stop_loss = round(max(0.05, fut_p - sign * sl_dist), 2)
        t1 = round(max(0.05, fut_p + sign * (1.2 * sl_dist)), 2)
        t2 = round(max(0.05, fut_p + sign * (2.2 * sl_dist)), 2)

        return {
            "symbol": symbol,
            "category": "FUTURES",
            "sub_category": sub_cat,
            "model_used": model_used,
            "active_model": model_used,
            "action": action,
            "lot_size": risk_adv["lot_size"],
            "prob_bullish": round(prob_up, 4),
            "confidence": round(max(prob_up, 1.0 - prob_up) * 100.0, 1),
            "contract_metrics": metrics,
            "risk_advisor": risk_adv,
            "trade_plan": {
                "entry_price": fut_p,
                "stop_loss": stop_loss,
                "target_1": t1,
                "target_2": t2,
                "lot_size": risk_adv["lot_size"],
                "estimated_margin_inr": risk_adv["estimated_margin_inr"],
            },
        }


futures_engine = FuturesEngineService()
