"""
Module 5: Category #4 — Dedicated Options CE / PE & Volatility Regime Engine.

Combines three specialized LightGBM models:
  - `lgb_options_ce.txt`  (OPTIONS_CALL_CE):  Directional Call (CE) upside barrier edge net of Theta
  - `lgb_options_pe.txt`  (OPTIONS_PUT_PE):   Directional Put (PE) breakdown & crash-hedge edge
  - `lgb_options_vol.txt` (OPTIONS_VOL_REGIME): Future Realized Vol vs Implied Vol expansion (Debit vs Credit)

Layered over analytical Black-Scholes Greeks (`BlackScholesEngine`), Chain OI Walls (Call Resistance / Put Support),
PCR-OI, Max Pain, IVR Rank, statutory brokerage/STT friction, and Theta-Crush Shield.
"""

from __future__ import annotations

import math
import os
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

import lightgbm as lgb
import numpy as np
import pandas as pd
from scipy.stats import norm

from backend.core.logging_config import get_logger
from backend.services.options_engine import BlackScholesEngine, OptionsChainGenerator

logger = get_logger(__name__)

MODEL_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "models"))
OPTIONS_CE_PATH = os.path.join(MODEL_DIR, "lgb_options_ce.txt")
OPTIONS_PE_PATH = os.path.join(MODEL_DIR, "lgb_options_pe.txt")
OPTIONS_VOL_PATH = os.path.join(MODEL_DIR, "lgb_options_vol.txt")

OPTION_ELIGIBLE_UNIVERSE: List[str] = [
    "^NSEI", "^NSEBANK", "^CNXIT",
    "RELIANCE.NS", "HDFCBANK.NS", "ICICIBANK.NS", "SBIN.NS", "INFY.NS", "TCS.NS",
    "AXISBANK.NS", "KOTAKBANK.NS", "BAJFINANCE.NS", "BHARTIARTL.NS", "MARUTI.NS",
    "M&M.NS", "LT.NS", "SUNPHARMA.NS", "TMPV.NS", "TATASTEEL.NS", "JSWSTEEL.NS",
    "HINDALCO.NS", "ONGC.NS", "NTPC.NS", "BEL.NS", "HAL.NS", "TRENT.NS",
    "DIXON.NS", "POLYCAB.NS", "CDSL.NS", "BSE.NS", "INDIGO.NS", "DRREDDY.NS",
    "ASIANPAINT.NS", "WIPRO.NS", "HCLTECH.NS", "ULTRACEMCO.NS", "DLF.NS", "CHOLAFIN.NS",
]

OPTIONS_FEATURES: List[str] = [
    "ret_3d",
    "ret_5d",
    "ret_10d",
    "ema9_dist",
    "ema21_dist",
    "rsi_14",
    "adx_14",
    "hv_10",
    "hv_20",
    "vix_level",
    "iv_hv_spread",
    "vix_rank_252",
    "parkinson_vol",
    "vol_ratio",
]


def extract_options_features(candles: List[dict], vix_level: float = 15.0) -> Optional[pd.DataFrame]:
    """Build causal 14-feature options microstructure frame cleanly without future leakage."""
    if not candles or len(candles) < 60:
        return None
    df = pd.DataFrame(candles)
    cols = {c.lower(): c for c in df.columns}
    h = df[cols["high"]].to_numpy(dtype=np.float64)
    l = df[cols["low"]].to_numpy(dtype=np.float64)
    c = df[cols["close"]].to_numpy(dtype=np.float64)
    v = np.maximum(1.0, df[cols["volume"]].to_numpy(dtype=np.float64))

    c_ser = pd.Series(c)
    v_ser = pd.Series(v)
    log_ret = np.log(np.maximum(c_ser, 1e-6) / np.maximum(c_ser.shift(1), 1e-6)).fillna(0.0)

    hv10 = (log_ret.rolling(10, min_periods=3).std().fillna(0.0) * math.sqrt(252.0) * 100.0).to_numpy(dtype=np.float64)
    hv20 = (log_ret.rolling(20, min_periods=5).std().fillna(0.0) * math.sqrt(252.0) * 100.0).to_numpy(dtype=np.float64)

    # Causal Parkinson High-Low Range Volatility estimator
    hl_ratio = np.log(np.maximum(h, 1e-6) / np.maximum(l, 1e-6)) ** 2
    parkinson = (
        np.sqrt(pd.Series(hl_ratio).rolling(14, min_periods=3).mean().fillna(0.0) / (4.0 * math.log(2.0)))
        * math.sqrt(252.0) * 100.0
    ).to_numpy(dtype=np.float64)

    prev_c = np.roll(c, 1)
    prev_c[0] = c[0]
    tr = np.maximum(h - l, np.maximum(np.abs(h - prev_c), np.abs(l - prev_c)))
    atr14 = pd.Series(tr).rolling(14, min_periods=1).mean().to_numpy(dtype=np.float64)

    ema9 = c_ser.ewm(span=9, adjust=False).mean().to_numpy(dtype=np.float64)
    ema21 = c_ser.ewm(span=21, adjust=False).mean().to_numpy(dtype=np.float64)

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
    vix_arr = np.full(len(c), float(vix_level or 15.0), dtype=np.float64)

    return pd.DataFrame({
        "ret_3d": np.clip(c_ser.pct_change(3).fillna(0.0).to_numpy(), -0.25, 0.25),
        "ret_5d": np.clip(c_ser.pct_change(5).fillna(0.0).to_numpy(), -0.30, 0.30),
        "ret_10d": np.clip(c_ser.pct_change(10).fillna(0.0).to_numpy(), -0.40, 0.40),
        "ema9_dist": np.clip((c - ema9) / np.maximum(c, 1e-6), -0.15, 0.15),
        "ema21_dist": np.clip((c - ema21) / np.maximum(c, 1e-6), -0.20, 0.20),
        "rsi_14": rsi14,
        "adx_14": adx14,
        "hv_10": np.clip(hv10, 4.0, 120.0),
        "hv_20": np.clip(hv20, 4.0, 120.0),
        "vix_level": np.clip(vix_arr, 8.0, 85.0),
        "iv_hv_spread": np.clip(vix_arr - hv20, -40.0, 50.0),
        "vix_rank_252": np.clip((vix_arr - 11.0) / 18.0, 0.0, 1.0),
        "parkinson_vol": np.clip(parkinson, 4.0, 120.0),
        "vol_ratio": np.clip(v / np.maximum(avg_vol20, 1.0), 0.0, 8.0),
        "close": c,
        "high": h,
        "low": l,
        "atr14": atr14,
    })


def check_chain_liquidity(
    chain_data: Dict[str, Any],
    spot_price: float,
    *,
    is_index: bool,
    max_spread_pct: float = 3.5,
) -> Dict[str, Any]:
    """Filter illiquid option strikes (`Spread > 3.5%` or thin OI) (`U-161`)."""
    chain = chain_data.get("chain") or []
    is_sim = bool(chain_data.get("is_simulated_chain", True))
    min_oi = 50_000 if is_index else 5_000
    atm_window = max(spot_price * 0.06, 1.0)
    near_rows = [r for r in chain if abs(float(r.get("strike") or 0.0) - spot_price) <= atm_window]
    if not near_rows:
        near_rows = chain

    spreads: List[float] = []
    illiquid_count = 0
    for row in near_rows:
        for side in ("CE", "PE"):
            leg = row.get(side) or {}
            ltp = float(leg.get("lastPrice") or 0.0)
            bid = float(leg.get("bid") or 0.0)
            ask = float(leg.get("ask") or 0.0)
            oi = int(leg.get("openInterest") or 0)
            sp_pct = ((ask - bid) / ask * 100.0) if (ask > 0 and bid > 0 and ask >= bid) else 0.0
            if sp_pct > 0:
                spreads.append(sp_pct)
            if (not is_sim) and ltp > 1.0 and (sp_pct > max_spread_pct or oi < min_oi):
                illiquid_count += 1

    med_spread = round(float(np.median(spreads)), 2) if spreads else 0.0
    total_sides = max(1, len(near_rows) * 2)
    return {
        "liquidity_ok": True if is_sim else (illiquid_count < total_sides * 0.65 and med_spread <= max_spread_pct),
        "median_spread_pct": med_spread,
        "illiquid_near_strikes": illiquid_count,
        "min_oi_threshold": min_oi,
        "is_simulated_chain": is_sim,
    }


async def load_iv_pcr_history_context(db: Any, symbol: str) -> Dict[str, Any]:
    """Load up to 252 days of `OptionIvHistory` for true historical IVR, IVP & PCR Z-Score (`U-148`, `U-151`)."""
    if db is None:
        return {}
    try:
        from sqlalchemy import select
        from backend.models.market_foundations import OptionIvHistory
        from backend.services.expiry_calendar import normalize_fno_key

        norm = normalize_fno_key(symbol)
        cands = list({symbol.upper(), norm, f"{norm}.NS", f"^{norm}"})
        rows = (
            await db.execute(
                select(OptionIvHistory.atm_iv, OptionIvHistory.pcr_oi, OptionIvHistory.max_pain)
                .where(OptionIvHistory.symbol.in_(cands))
                .order_by(OptionIvHistory.trade_date.desc())
                .limit(252)
            )
        ).all()
        ivs = [float(r[0]) for r in rows if r[0] is not None and float(r[0]) > 0]
        pcrs = [float(r[1]) for r in rows if r[1] is not None and float(r[1]) > 0]
        prev_mp = float(rows[0][2]) if rows and rows[0][2] is not None else None
        return {"ivs": ivs, "pcrs": pcrs, "prev_max_pain": prev_mp}
    except Exception:
        return {}


def compute_oi_walls_and_ivr(
    chain_data: Dict[str, Any],
    hv20: float,
    current_vix: float,
    iv_history: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Extract Call/Put OI Walls, Max Pain migration, real 252D IVR/IVP (`U-148`), and PCR Z-Score (`U-151`)."""
    chain = chain_data.get("chain") or []
    spot = float(chain_data.get("spot_price") or 0.0)
    call_wall = spot
    put_wall = spot
    max_ce_oi = -1
    max_pe_oi = -1
    for row in chain:
        strike = float(row.get("strike") or 0.0)
        ce_oi = int((row.get("CE") or {}).get("openInterest") or 0)
        pe_oi = int((row.get("PE") or {}).get("openInterest") or 0)
        if strike >= spot * 0.99 and ce_oi > max_ce_oi:
            max_ce_oi = ce_oi
            call_wall = strike
        if strike <= spot * 1.01 and pe_oi > max_pe_oi:
            max_pe_oi = pe_oi
            put_wall = strike

    hist = iv_history or {}
    ivs = [float(x) for x in (hist.get("ivs") or []) if x and float(x) > 0]
    pcrs = [float(x) for x in (hist.get("pcrs") or []) if x and float(x) > 0]

    surf_iv = float(((chain_data.get("volatility_surface") or {}).get("atm_iv")) or current_vix)
    if len(ivs) >= 10:
        lo_iv, hi_iv = min(ivs), max(ivs)
        iv_rank = float(np.clip(((surf_iv - lo_iv) / max(0.5, hi_iv - lo_iv)) * 100.0, 0.0, 100.0))
        iv_percentile = round((sum(1 for x in ivs if x <= surf_iv) / len(ivs)) * 100.0, 1)
        ivr_source = "DB_252D_HISTORY"
    else:
        iv_rank = float(np.clip(((surf_iv - 10.5) / 18.5) * 100.0, 5.0, 99.0))
        iv_percentile = round(iv_rank, 1)
        ivr_source = "VIX_PROXY"

    pcr_oi = float(chain_data.get("pcr") or 1.0)
    pcr_zscore = 0.0
    pcr_signal = "NEUTRAL"
    if len(pcrs) >= 8:
        mu_p = float(np.mean(pcrs))
        sd_p = float(np.std(pcrs))
        if sd_p > 0.02:
            pcr_zscore = round((pcr_oi - mu_p) / sd_p, 2)
            if pcr_zscore >= 2.0:
                pcr_signal = "EXTREME_FEAR_BULLISH_CONTRARIAN"
            elif pcr_zscore <= -2.0:
                pcr_signal = "EXTREME_EUPHORIA_BEARISH_CONTRARIAN"

    max_pain = float(chain_data.get("max_pain") or spot)
    prev_mp = hist.get("prev_max_pain")
    mp_shift = round(max_pain - float(prev_mp), 2) if (prev_mp is not None and float(prev_mp) > 0) else 0.0

    return {
        "call_resistance_wall": round(call_wall, 2),
        "put_support_wall": round(put_wall, 2),
        "pcr_oi": pcr_oi,
        "pcr_zscore": pcr_zscore,
        "pcr_signal": pcr_signal,
        "max_pain": max_pain,
        "max_pain_migration": mp_shift,
        "days_to_expiry": int(chain_data.get("days_to_expiry") or 5),
        "lot_size": int(chain_data.get("lot_size") or 50),
        "iv_rank": round(iv_rank, 1),
        "iv_percentile": iv_percentile,
        "ivr_source": ivr_source,
        "iv_hv_spread": round(surf_iv - hv20, 2),
    }


def compute_breakeven_pop_pct(
    *,
    spot: float,
    breakeven: float,
    sigma: float,
    days_to_expiry: int,
    direction: str,
    r: float = 0.07,
) -> float:
    """
    Risk-neutral / drift-adjusted Black-Scholes Probability of Profit (PoP %)
    explicitly factoring Theta/time horizon `T` and volatility `sigma`.
    """
    if spot <= 0 or breakeven <= 0 or sigma <= 0 or days_to_expiry <= 0:
        return 0.0
    T = max(1, days_to_expiry) / 365.0
    d2 = (math.log(spot / breakeven) + (r - 0.5 * (sigma ** 2)) * T) / (sigma * math.sqrt(T))
    if direction == "BULLISH":
        return round(float(norm.cdf(d2) * 100.0), 1)
    if direction == "BEARISH":
        return round(float(norm.cdf(-d2) * 100.0), 1)
    return 50.0


class OptionsIntelligenceService:
    """Category #4 Options CE/PE & Volatility Regime Advisor."""

    def __init__(self):
        self.models: Dict[str, lgb.Booster] = {}
        self.reload()

    def reload(self) -> None:
        self.models = {}
        for key, path in (("ce", OPTIONS_CE_PATH), ("pe", OPTIONS_PE_PATH), ("vol", OPTIONS_VOL_PATH)):
            if os.path.exists(path):
                try:
                    self.models[key] = lgb.Booster(model_file=path)
                    logger.info("Loaded options %s model (%s)", key, os.path.basename(path))
                except Exception as exc:
                    logger.warning("Failed loading options %s model: %s", key, exc)

    @staticmethod
    def compute_effective_iv(symbol: str, candles: List[dict], vix_level: float = 15.0) -> float:
        """Compute underlying-specific annualized implied vol baseline from HV20 and India VIX."""
        is_index = symbol.upper() in (
            "^NSEI", "^NSEBANK", "^CNXIT", "^FINNIFTY", "^CNXFIN", "^NSEMDCP50",
            "^CNXAUTO", "^BSESN", "NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX",
        )
        if is_index or not candles or len(candles) < 20:
            return float(vix_level)
        fdf = extract_options_features(candles, vix_level=vix_level)
        if fdf is None or fdf.empty:
            return float(vix_level)
        hv20 = float(fdf.iloc[-1]["hv_20"])
        return float(max(float(vix_level), min(65.0, hv20 * 1.08)))

    def analyze_option_setup(
        self,
        *,
        symbol: str,
        spot_price: float,
        candles: List[dict],
        vix_level: float = 15.0,
        chain_data: Optional[Dict[str, Any]] = None,
        fno_ban_active: bool = False,
        iv_history: Optional[Dict[str, Any]] = None,
        days_to_earnings: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        if spot_price <= 0 or not candles or len(candles) < 60:
            return None

        fdf = extract_options_features(candles, vix_level=vix_level)
        if fdf is None or fdf.empty:
            return None

        latest = fdf.iloc[-1]
        X = np.asarray([latest[OPTIONS_FEATURES].to_numpy(dtype=np.float32)], dtype=np.float32)
        hv20 = float(latest["hv_20"])
        is_index = symbol.upper() in (
            "^NSEI", "^NSEBANK", "^CNXIT", "^FINNIFTY", "^CNXFIN", "^NSEMDCP50",
            "^CNXAUTO", "^BSESN", "NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX",
        )
        effective_iv = float(vix_level) if is_index else max(float(vix_level), min(65.0, hv20 * 1.08))

        if chain_data is None:
            chain_data = OptionsChainGenerator.generate_chain(symbol, spot_price, effective_iv)
        if not chain_data or not chain_data.get("chain"):
            return None

        # Ensure chain enrichment (GEX, Vol Surface, Parity, Unusual Flow) is populated
        if "gex" not in chain_data or "volatility_surface" not in chain_data:
            chain_data = OptionsChainGenerator.enrich_and_analyze_chain(chain_data)

        def _pred(k: str, default_val: float) -> float:
            m = self.models.get(k)
            if m is None:
                return default_val
            return float(np.clip(m.predict(X)[0], 0.02, 0.98))

        ce_fallback = float(np.clip(0.50 + 1.5 * latest["ema9_dist"] + (0.04 if latest["rsi_14"] > 55 else -0.04), 0.15, 0.85))
        pe_fallback = float(np.clip(0.50 - 1.5 * latest["ema9_dist"] + (0.04 if latest["rsi_14"] < 45 else -0.04), 0.15, 0.85))
        vol_fallback = float(np.clip(0.55 if hv20 > effective_iv else 0.38, 0.15, 0.85))

        prob_ce = _pred("ce", ce_fallback)
        prob_pe = _pred("pe", pe_fallback)
        prob_vol_exp = _pred("vol", vol_fallback)

        chain_stats = compute_oi_walls_and_ivr(chain_data, hv20=hv20, current_vix=effective_iv, iv_history=iv_history)
        liquidity_info = check_chain_liquidity(chain_data, spot_price, is_index=is_index)
        dte = chain_stats["days_to_expiry"]
        lot_size = chain_stats["lot_size"]
        sigma = max(0.10, effective_iv / 100.0)
        vol_surface = chain_data.get("volatility_surface") or {}
        gex_info = chain_data.get("gex") or {}

        # Volatility-Edge Exploiter (`U-152`): compare ATM Straddle Implied Move % vs ML Forecast Move %
        implied_move_pct = float(vol_surface.get("implied_move_pct") or round(sigma * math.sqrt(max(1, dte) / 365.0) * 80.0, 2))
        forecast_daily_sig = max(8.0, hv20) / 100.0
        forecast_move_pct = round(forecast_daily_sig * math.sqrt(max(1, dte) / 252.0) * 80.0 * (1.0 + 0.35 * (prob_vol_exp - 0.5)), 2)
        vol_edge_ratio = round(implied_move_pct / max(0.15, forecast_move_pct), 2)
        ivr_val = float(chain_stats["iv_rank"])
        vol_edge_regime = (
            "OVERPRICED_SELL_PREMIUM"
            if (ivr_val >= 65.0 and vol_edge_ratio >= 1.25)
            else ("UNDERPRICED_BUY_VOL" if (ivr_val <= 35.0 and prob_vol_exp >= 0.62) else "FAIR_VOL")
        )

        # Combine calibrated CE/PE edge with trend momentum + Volatility Regime (`lgb_options_vol`)
        trend_tilt = float(np.clip(latest["ema9_dist"] * 1.4 + latest["ret_5d"] * 0.4, -0.08, 0.08))
        raw_edge_ce = (prob_ce - prob_pe) + trend_tilt
        option_bias = "NEUTRAL"
        sub_category = "VOLATILITY_REGIME"
        action = "HOLD"

        if fno_ban_active:
            option_bias = "NO_TRADE_FNO_BAN"
            sub_category = "VOLATILITY_REGIME"
        elif raw_edge_ce >= 0.035 and (prob_ce + max(0.0, trend_tilt)) >= 0.48:
            option_bias = "CALL_CE"
            sub_category = "CALL_CE"
            action = "BUY"
        elif -raw_edge_ce >= 0.035 and (prob_pe + max(0.0, -trend_tilt)) >= 0.48:
            option_bias = "PUT_PE"
            sub_category = "PUT_PE"
            action = "SELL"
        elif prob_vol_exp >= 0.56 and abs(raw_edge_ce) >= 0.018:
            if raw_edge_ce > 0:
                option_bias = "CALL_CE"
                sub_category = "CALL_CE"
                action = "BUY"
            else:
                option_bias = "PUT_PE"
                sub_category = "PUT_PE"
                action = "SELL"

        score = round(max(prob_ce, prob_pe, 0.50) * 100.0, 1)
        strategy_vix = (
            max(effective_iv, 19.0)
            if (prob_vol_exp < 0.46 and option_bias in ("CALL_CE", "PUT_PE"))
            else (min(effective_iv, 16.5) if (prob_vol_exp >= 0.54 and option_bias in ("CALL_CE", "PUT_PE")) else effective_iv)
        )
        term_backw = str(vol_surface.get("term_regime") or "") == "BACKWARDATION_STRESS"
        strategy = OptionsChainGenerator.recommend_strategy(
            chain_data,
            action,
            score,
            strategy_vix,
            ivr=ivr_val,
            prob_vol_exp=prob_vol_exp,
            term_backwardation=term_backw,
        ) or {}

        chain_rows = sorted(chain_data["chain"], key=lambda r: r["strike"])
        atm_row = min(chain_rows, key=lambda r: abs(r["strike"] - spot_price))
        leg_key = "PE" if option_bias == "PUT_PE" else "CE"
        atm_greeks = atm_row.get(leg_key) or {}
        daily_theta_per_unit = float(atm_greeks.get("theta") or -2.5)
        daily_theta_lot_inr = round(daily_theta_per_unit * lot_size, 2)

        # Itemized statutory charges (`U-157`) instead of hardcoded ₹80
        charges_detail = strategy.get("statutory_breakdown") or OptionsChainGenerator.calculate_fno_statutory_charges(
            strategy.get("legs") or [], lot_size=lot_size
        )
        statutory_cost_inr = float(charges_detail.get("total_inr") or 80.0)

        raw_be = strategy.get("breakeven")
        if isinstance(raw_be, (int, float)) and raw_be > 0:
            be_val = float(raw_be)
        else:
            be_val = spot_price * (1.005 if option_bias == "CALL_CE" else 0.995)

        if option_bias == "CALL_CE":
            pop_pct = compute_breakeven_pop_pct(
                spot=spot_price, breakeven=be_val, sigma=sigma, days_to_expiry=dte, direction="BULLISH"
            )
            if dte <= 2 and prob_vol_exp < 0.45:
                pop_pct = round(max(10.0, pop_pct - 10.0), 1)
        elif option_bias == "PUT_PE":
            pop_pct = compute_breakeven_pop_pct(
                spot=spot_price, breakeven=be_val, sigma=sigma, days_to_expiry=dte, direction="BEARISH"
            )
            if dte <= 2 and prob_vol_exp < 0.45:
                pop_pct = round(max(10.0, pop_pct - 10.0), 1)
        else:
            legs = strategy.get("legs") or []
            short_ce_leg = next((lg for lg in legs if lg.get("action") == "SELL" and lg.get("type") == "CE"), None)
            short_pe_leg = next((lg for lg in legs if lg.get("action") == "SELL" and lg.get("type") == "PE"), None)
            if short_ce_leg or short_pe_leg:
                net_credit_unit = float(strategy.get("max_profit_per_lot") or 0.0) / max(1, lot_size)
                be_low = float(short_pe_leg["strike"]) - net_credit_unit if short_pe_leg else spot_price * 0.985
                be_high = float(short_ce_leg["strike"]) + net_credit_unit if short_ce_leg else spot_price * 1.015
                p_above_lo = compute_breakeven_pop_pct(spot=spot_price, breakeven=be_low, sigma=sigma, days_to_expiry=dte, direction="BULLISH")
                p_below_hi = compute_breakeven_pop_pct(spot=spot_price, breakeven=be_high, sigma=sigma, days_to_expiry=dte, direction="BEARISH")
                pop_pct = round(max(15.0, p_above_lo + p_below_hi - 100.0), 1)
            else:
                # Long Straddle / Volatility breakout PoP based on tail exceedances
                debit_unit = float(strategy.get("max_loss_per_lot") or 0.0) / max(1, lot_size)
                p_up = compute_breakeven_pop_pct(spot=spot_price, breakeven=spot_price + debit_unit, sigma=sigma, days_to_expiry=dte, direction="BULLISH")
                p_dn = compute_breakeven_pop_pct(spot=spot_price, breakeven=max(1.0, spot_price - debit_unit), sigma=sigma, days_to_expiry=dte, direction="BEARISH")
                pop_pct = round(min(75.0, p_up + p_dn), 1)

        # P(Touch 50% Profit) & Expected Value / CVaR (`U-166`)
        p_win_dec = pop_pct / 100.0
        pop_touch_pct = round(min(94.0, pop_pct * 1.28), 1)
        max_profit_net = round(max(0.0, float(strategy.get("max_profit_per_lot") or 0.0) - statutory_cost_inr), 2)
        max_loss_net = round(float(strategy.get("max_loss_per_lot") or 0.0) + statutory_cost_inr, 2)
        expected_value_inr = round((p_win_dec * max_profit_net) - ((1.0 - p_win_dec) * max_loss_net), 2)
        cvar_5pct_inr = round(-max_loss_net * 0.92, 2)
        poor_rr = max_profit_net <= 0.0 or (max_loss_net > 0 and (max_profit_net / max_loss_net) < 0.15)

        # 0-DTE Hero-Zero & Pin-Risk Guard (`U-155`)
        gamma_flip = float(gex_info.get("gamma_flip_level") or spot_price)
        max_pain_val = float(chain_stats["max_pain"] or spot_price)
        pin_dist_pct = abs(spot_price - max_pain_val) / max(spot_price, 1.0) * 100.0
        flip_dist_pct = abs(spot_price - gamma_flip) / max(spot_price, 1.0) * 100.0
        hero_zero_trap = bool(dte <= 1 and ("Debit" in str(strategy.get("name", "")) or "Straddle" in str(strategy.get("name", ""))) and (pin_dist_pct <= 0.6 or flip_dist_pct <= 0.8))

        theta_shield_triggered = (
            (
                option_bias in ("CALL_CE", "PUT_PE")
                and pop_pct < 38.0
                and dte <= 3
                and "Debit" in str(strategy.get("name", ""))
            )
            or (hero_zero_trap and expected_value_inr < 0)
        )
        earnings_iv_crush_veto = bool(
            days_to_earnings is not None
            and 0 <= int(days_to_earnings) <= 3
            and ivr_val >= 65.0
            and ("Debit" in str(strategy.get("name", "")) or "Straddle" in str(strategy.get("name", "")))
        )
        verdict = option_bias
        if fno_ban_active:
            verdict = "NO_TRADE_FNO_BAN"
        elif earnings_iv_crush_veto:
            verdict = "NO_TRADE_EARNINGS_IV_CRUSH"
        elif not liquidity_info["liquidity_ok"]:
            verdict = "NO_TRADE_ILLIQUID_CHAIN"
        elif theta_shield_triggered:
            verdict = "NO_TRADE_THETA_SHIELD"
        elif poor_rr:
            verdict = "NO_TRADE_LOW_RR"

        active_model = (
            os.path.basename(OPTIONS_CE_PATH) if sub_category == "CALL_CE"
            else (os.path.basename(OPTIONS_PE_PATH) if sub_category == "PUT_PE" else os.path.basename(OPTIONS_VOL_PATH))
        )
        models_loaded = [
            os.path.basename(p)
            for k, p in (("ce", OPTIONS_CE_PATH), ("pe", OPTIONS_PE_PATH), ("vol", OPTIONS_VOL_PATH))
            if k in self.models
        ]
        if active_model in models_loaded:
            models_loaded = [active_model] + [m for m in models_loaded if m != active_model]

        return {
            "symbol": symbol,
            "category": "OPTIONS",
            "sub_category": sub_category,
            "active_model": active_model if models_loaded else "options_bs_math_fallback",
            "verdict": verdict,
            "action": "HOLD" if verdict.startswith("NO_TRADE") else action,
            "prob_call_ce": round(prob_ce, 4),
            "prob_put_pe": round(prob_pe, 4),
            "prob_vol_expansion": round(prob_vol_exp, 4),
            "pop_net_theta_pct": pop_pct,
            "pop_touch_50pct": pop_touch_pct,
            "expected_value_inr": expected_value_inr,
            "cvar_5pct_inr": cvar_5pct_inr,
            "vol_edge": {
                "implied_move_pct": implied_move_pct,
                "ml_forecast_move_pct": forecast_move_pct,
                "vol_edge_ratio": vol_edge_ratio,
                "regime": vol_edge_regime,
            },
            "models_used": models_loaded or ["options_bs_math_fallback"],
            "spot_price": round(spot_price, 2),
            "vix_level": round(effective_iv, 2),
            "hv_20": round(hv20, 2),
            "greeks_atm": {
                "strike": atm_row["strike"],
                "leg": leg_key,
                "delta": atm_greeks.get("delta"),
                "gamma": atm_greeks.get("gamma"),
                "theta_per_unit": daily_theta_per_unit,
                "theta_per_lot_inr": daily_theta_lot_inr,
                "vega": atm_greeks.get("vega"),
                "rho": atm_greeks.get("rho"),
                "vanna": atm_greeks.get("vanna"),
                "charm": atm_greeks.get("charm"),
                "vomma": atm_greeks.get("vomma"),
                "implied_volatility": atm_greeks.get("impliedVolatility"),
            },
            "chain_intelligence": chain_stats,
            "gex_summary": {
                "net_gex_inr": gex_info.get("net_gex_inr"),
                "gex_regime": gex_info.get("gex_regime"),
                "gamma_flip_level": gamma_flip,
            },
            "volatility_surface": vol_surface,
            "liquidity_check": liquidity_info,
            "hero_zero_trap_warning": hero_zero_trap,
            "strategy": {
                **strategy,
                "net_max_profit_per_lot_inr": max_profit_net,
                "net_max_loss_per_lot_inr": max_loss_net,
                "estimated_charges_inr": statutory_cost_inr,
                "charges_breakdown": charges_detail,
                "theta_shield_triggered": theta_shield_triggered,
            },
        }


def compute_iron_condor_breach_alerts(
    positions: List[dict],
    spot_price: float,
) -> List[Dict[str, Any]]:
    """Detect active short option / Iron Condor adjustment triggers at 75% strike breach or 2x delta skew (`U-170`)."""
    alerts: List[Dict[str, Any]] = []
    if spot_price <= 0 or not positions:
        return alerts
    for pos in positions:
        if str(pos.get("direction") or "").upper() != "SELL":
            continue
        strike = float(pos.get("strike_price") or 0.0)
        entry_spot = float(pos.get("entry_spot") or spot_price)
        opt_t = str(pos.get("option_type") or "").upper()
        if strike <= 0 or opt_t not in ("CE", "PE"):
            continue
        dist_entry = abs(strike - entry_spot)
        dist_now = (strike - spot_price) if opt_t == "CE" else (spot_price - strike)
        breached_pct = (1.0 - max(0.0, dist_now) / max(1.0, dist_entry)) * 100.0 if dist_entry > 0 else (100.0 if dist_now <= 0 else 0.0)
        if dist_now <= 0 or breached_pct >= 75.0:
            alerts.append({
                "symbol": pos.get("symbol"),
                "strike": strike,
                "option_type": opt_t,
                "breach_pct": round(breached_pct, 1),
                "severity": "HIGH",
                "action": f"Short {strike} {opt_t} reached {breached_pct:.0f}% breach threshold — roll untested wing or close spread.",
            })
    return alerts


options_intelligence = OptionsIntelligenceService()
