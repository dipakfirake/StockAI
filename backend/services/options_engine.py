"""
Options pricing, higher-order Greeks, volatility surface, GEX, multi-leg payoff & margin engine (`U-144`..`U-165`).
"""
from __future__ import annotations

import hashlib
import math
from datetime import date, datetime
from typing import Any, Dict, List, Optional

import numpy as np
from scipy.optimize import brentq
from scipy.stats import norm

# 15-minute minimum fractional trading year on 0-DTE expiry day (`U-154`), replacing artificial 3.65d clamps
_MIN_EXPIRY_T = 15.0 / (365.0 * 24.0 * 60.0)


class BlackScholesEngine:
    @staticmethod
    def d1(S, K, T, r, sigma, q: float = 0.0):
        if T <= _MIN_EXPIRY_T or S <= 0.0 or K <= 0.0:
            return 0.0
        sigma = max(0.001, float(sigma))
        denom = sigma * math.sqrt(T)
        return (math.log(S / K) + (r - q + 0.5 * sigma ** 2) * T) / denom if denom > 0 else 0.0

    @staticmethod
    def d2(S, K, T, r, sigma, q: float = 0.0):
        if T <= _MIN_EXPIRY_T or S <= 0.0 or K <= 0.0:
            return 0.0
        sigma = max(0.001, float(sigma))
        return BlackScholesEngine.d1(S, K, T, r, sigma, q=q) - sigma * math.sqrt(T)

    @staticmethod
    def call_price(S, K, T, r, sigma, q: float = 0.0):
        if S <= 0 or K <= 0:
            return 0.0
        if T <= _MIN_EXPIRY_T:
            return max(0.0, S - K)
        d1 = BlackScholesEngine.d1(S, K, T, r, sigma, q=q)
        d2 = BlackScholesEngine.d2(S, K, T, r, sigma, q=q)
        return max(0.0, S * math.exp(-q * T) * norm.cdf(d1) - K * math.exp(-r * T) * norm.cdf(d2))

    @staticmethod
    def put_price(S, K, T, r, sigma, q: float = 0.0):
        if S <= 0 or K <= 0:
            return 0.0
        if T <= _MIN_EXPIRY_T:
            return max(0.0, K - S)
        d1 = BlackScholesEngine.d1(S, K, T, r, sigma, q=q)
        d2 = BlackScholesEngine.d2(S, K, T, r, sigma, q=q)
        return max(0.0, K * math.exp(-r * T) * norm.cdf(-d2) - S * math.exp(-q * T) * norm.cdf(-d1))

    @staticmethod
    def call_delta(S, K, T, r, sigma, q: float = 0.0):
        if S <= 0 or K <= 0:
            return 0.0
        if T <= _MIN_EXPIRY_T:
            return 1.0 if S > K else 0.0
        d1 = BlackScholesEngine.d1(S, K, T, r, sigma, q=q)
        return float(math.exp(-q * T) * norm.cdf(d1))

    @staticmethod
    def put_delta(S, K, T, r, sigma, q: float = 0.0):
        if S <= 0 or K <= 0:
            return 0.0
        if T <= _MIN_EXPIRY_T:
            return -1.0 if K > S else 0.0
        d1 = BlackScholesEngine.d1(S, K, T, r, sigma, q=q)
        return float(math.exp(-q * T) * (norm.cdf(d1) - 1.0))

    @staticmethod
    def gamma(S, K, T, r, sigma, q: float = 0.0):
        if T <= _MIN_EXPIRY_T or S <= 0.0 or K <= 0.0:
            return 0.0
        sigma = max(0.001, float(sigma))
        d1 = BlackScholesEngine.d1(S, K, T, r, sigma, q=q)
        denom = S * sigma * math.sqrt(T)
        return float(math.exp(-q * T) * norm.pdf(d1) / denom) if denom > 0 else 0.0

    @staticmethod
    def call_theta(S, K, T, r, sigma, q: float = 0.0):
        if T <= _MIN_EXPIRY_T or S <= 0.0 or K <= 0.0:
            return 0.0
        sigma = max(0.001, float(sigma))
        d1 = BlackScholesEngine.d1(S, K, T, r, sigma, q=q)
        d2 = BlackScholesEngine.d2(S, K, T, r, sigma, q=q)
        p1 = -(S * math.exp(-q * T) * norm.pdf(d1) * sigma) / (2.0 * math.sqrt(T))
        p2 = r * K * math.exp(-r * T) * norm.cdf(d2)
        p3 = q * S * math.exp(-q * T) * norm.cdf(d1)
        return float((p1 - p2 + p3) / 365.0)

    @staticmethod
    def put_theta(S, K, T, r, sigma, q: float = 0.0):
        if T <= _MIN_EXPIRY_T or S <= 0.0 or K <= 0.0:
            return 0.0
        sigma = max(0.001, float(sigma))
        d1 = BlackScholesEngine.d1(S, K, T, r, sigma, q=q)
        d2 = BlackScholesEngine.d2(S, K, T, r, sigma, q=q)
        p1 = -(S * math.exp(-q * T) * norm.pdf(d1) * sigma) / (2.0 * math.sqrt(T))
        p2 = r * K * math.exp(-r * T) * norm.cdf(-d2)
        p3 = q * S * math.exp(-q * T) * norm.cdf(-d1)
        return float((p1 + p2 - p3) / 365.0)

    @staticmethod
    def vega(S, K, T, r, sigma, q: float = 0.0):
        if T <= _MIN_EXPIRY_T or S <= 0.0 or K <= 0.0:
            return 0.0
        sigma = max(0.001, float(sigma))
        d1 = BlackScholesEngine.d1(S, K, T, r, sigma, q=q)
        return float((S * math.exp(-q * T) * norm.pdf(d1) * math.sqrt(T)) / 100.0)

    @staticmethod
    def rho(S, K, T, r, sigma, is_call: bool = True, q: float = 0.0) -> float:
        if T <= _MIN_EXPIRY_T or S <= 0.0 or K <= 0.0:
            return 0.0
        d2 = BlackScholesEngine.d2(S, K, T, r, sigma, q=q)
        if is_call:
            return float((K * T * math.exp(-r * T) * norm.cdf(d2)) / 100.0)
        return float((-K * T * math.exp(-r * T) * norm.cdf(-d2)) / 100.0)

    @staticmethod
    def vanna(S, K, T, r, sigma, q: float = 0.0) -> float:
        """2nd-order cross sensitivity dDelta/dIV (per 1% IV change)."""
        if T <= _MIN_EXPIRY_T or S <= 0.0 or K <= 0.0:
            return 0.0
        sig = max(0.001, float(sigma))
        d1 = BlackScholesEngine.d1(S, K, T, r, sig, q=q)
        d2 = BlackScholesEngine.d2(S, K, T, r, sig, q=q)
        return float((-math.exp(-q * T) * norm.pdf(d1) * d2) / (sig * 100.0))

    @staticmethod
    def vomma(S, K, T, r, sigma, q: float = 0.0) -> float:
        """2nd-order vol convexity dVega/dIV (`Volga`, per 1% IV change)."""
        if T <= _MIN_EXPIRY_T or S <= 0.0 or K <= 0.0:
            return 0.0
        sig = max(0.001, float(sigma))
        d1 = BlackScholesEngine.d1(S, K, T, r, sig, q=q)
        d2 = BlackScholesEngine.d2(S, K, T, r, sig, q=q)
        v = BlackScholesEngine.vega(S, K, T, r, sig, q=q)
        return float(v * d1 * d2 / (sig * 100.0))

    @staticmethod
    def charm(S, K, T, r, sigma, is_call: bool = True, q: float = 0.0) -> float:
        """2nd-order daily Delta decay `-dDelta/dt` (`/ 365.0`) critical on 0-DTE pinning."""
        if T <= _MIN_EXPIRY_T or S <= 0.0 or K <= 0.0:
            return 0.0
        sig = max(0.001, float(sigma))
        sqrt_t = math.sqrt(T)
        d1 = BlackScholesEngine.d1(S, K, T, r, sig, q=q)
        d2 = d1 - sig * sqrt_t
        denom = 2.0 * T * sig * sqrt_t
        inner = math.exp(-q * T) * norm.pdf(d1) * ((2.0 * (r - q) * T - d2 * sig * sqrt_t) / denom)
        adj = q * math.exp(-q * T) * (norm.cdf(d1) if is_call else (norm.cdf(d1) - 1.0))
        return float((adj - inner) / 365.0)

    @staticmethod
    def speed(S, K, T, r, sigma, q: float = 0.0) -> float:
        """3rd-order gamma rate of change vs spot `dGamma/dSpot`."""
        if T <= _MIN_EXPIRY_T or S <= 0.0 or K <= 0.0:
            return 0.0
        sig = max(0.001, float(sigma))
        d1 = BlackScholesEngine.d1(S, K, T, r, sig, q=q)
        g = BlackScholesEngine.gamma(S, K, T, r, sig, q=q)
        return float(-(g / S) * (d1 / (sig * math.sqrt(T)) + 1.0))

    @staticmethod
    def implied_volatility(
        option_price: float,
        S: float,
        K: float,
        T: float,
        r: float = 0.07,
        is_call: bool = True,
        q: float = 0.0,
    ) -> Optional[float]:
        """
        Newton-Raphson + Brent hybrid Black-Scholes IV solver (`U-144`).
        Returns annualized sigma as decimal (e.g. `0.185` for 18.5%), or `None` if invalid/below intrinsic.
        """
        if option_price <= 0.0 or S <= 0.0 or K <= 0.0 or T <= _MIN_EXPIRY_T:
            return None

        intrinsic = (
            max(0.0, S * math.exp(-q * T) - K * math.exp(-r * T))
            if is_call
            else max(0.0, K * math.exp(-r * T) - S * math.exp(-q * T))
        )
        if option_price <= intrinsic + 1e-4:
            return None

        def _objective(sig: float) -> float:
            px = (
                BlackScholesEngine.call_price(S, K, T, r, sig, q=q)
                if is_call
                else BlackScholesEngine.put_price(S, K, T, r, sig, q=q)
            )
            return px - option_price

        # 1. Fast Newton-Raphson loop
        sigma = 0.22
        for _ in range(18):
            diff = _objective(sigma)
            if abs(diff) < 1e-5:
                return float(max(0.01, min(4.0, sigma)))
            vega_unit = BlackScholesEngine.vega(S, K, T, r, sigma, q=q) * 100.0
            if vega_unit < 1e-6:
                break
            step = diff / vega_unit
            sigma_next = max(0.005, min(4.5, sigma - step))
            if abs(sigma_next - sigma) < 1e-6:
                return float(sigma_next)
            sigma = sigma_next

        # 2. Guaranteed Brent fallback
        try:
            lo, hi = 0.005, 5.0
            f_lo, f_hi = _objective(lo), _objective(hi)
            if f_lo * f_hi <= 0:
                solved = float(brentq(_objective, lo, hi, xtol=1e-6, maxiter=60))
                return float(max(0.005, min(5.0, solved)))
        except Exception:
            pass
        return None

    @staticmethod
    def calculate_greeks(S, K, T, r, sigma, is_call=True, q: float = 0.0):
        price_fn = BlackScholesEngine.call_price if is_call else BlackScholesEngine.put_price
        delta_fn = BlackScholesEngine.call_delta if is_call else BlackScholesEngine.put_delta
        theta_fn = BlackScholesEngine.call_theta if is_call else BlackScholesEngine.put_theta
        return {
            "premium": round(price_fn(S, K, T, r, sigma, q=q), 2),
            "delta": round(delta_fn(S, K, T, r, sigma, q=q), 4),
            "gamma": round(BlackScholesEngine.gamma(S, K, T, r, sigma, q=q), 6),
            "theta": round(theta_fn(S, K, T, r, sigma, q=q), 2),
            "vega": round(BlackScholesEngine.vega(S, K, T, r, sigma, q=q), 2),
            "rho": round(BlackScholesEngine.rho(S, K, T, r, sigma, is_call=is_call, q=q), 3),
            "vanna": round(BlackScholesEngine.vanna(S, K, T, r, sigma, q=q), 5),
            "vomma": round(BlackScholesEngine.vomma(S, K, T, r, sigma, q=q), 4),
            "charm": round(BlackScholesEngine.charm(S, K, T, r, sigma, is_call=is_call, q=q), 5),
            "speed": round(BlackScholesEngine.speed(S, K, T, r, sigma, q=q), 7),
        }


class OptionsChainGenerator:
    """Generates realistic options chain based on spot price."""
    
    @staticmethod
    def get_step_size(symbol: str, spot: float) -> int:
        from backend.services.expiry_calendar import get_step_size as _cal_step
        return _cal_step(symbol, spot)

    LOT_SIZES = {
        "^NSEI": 75, "NIFTY": 75, "NIFTY50": 75, "NIFTY.NS": 75,
        "^NSEBANK": 30, "BANKNIFTY": 30, "NIFTYBANK": 30, "BANKNIFTY.NS": 30,
        "^FINNIFTY": 65, "^CNXFIN": 65, "FINNIFTY": 65, "FINNIFTY.NS": 65,
        "^CNXMIDCAP": 120, "MIDCPNIFTY": 120, "^NSEMDCP50": 120,
        "^BSESN": 20, "SENSEX": 20,
        "^CNXIT": 25, "NIFTYIT": 25, "NIFTYIT.NS": 25,
        "RELIANCE": 500, "RELIANCE.NS": 500,
        "TCS": 175, "TCS.NS": 175,
        "HDFCBANK": 550, "HDFCBANK.NS": 550,
        "ICICIBANK": 700, "ICICIBANK.NS": 700,
        "INFY": 400, "INFY.NS": 400,
        "SBIN": 750, "SBIN.NS": 750,
        "BHARTIARTL": 475, "BHARTIARTL.NS": 475,
        "ITC": 1600, "ITC.NS": 1600,
        "MARUTI": 50, "MARUTI.NS": 50,
        "BAJFINANCE": 125, "BAJFINANCE.NS": 125,
        "TMPV": 700, "TMPV.NS": 700, "TMCV": 700, "TMCV.NS": 700,
    }

    @staticmethod
    def get_lot_size(symbol: str, spot_price: float = 0.0) -> int:
        from backend.services.expiry_calendar import get_lot_size as _cal_lot
        return _cal_lot(symbol, spot_price=spot_price)

    @staticmethod
    def compute_expiry_time_years(expiry_iso: str, now_ist: Optional[datetime] = None) -> float:
        """Fractional trading-year expiry down to 15 minutes on 0-DTE expiry day (`U-154`)."""
        from backend.core.market_hours import get_current_ist_time
        now_ref = now_ist or get_current_ist_time()
        try:
            exp_dt = date.fromisoformat(str(expiry_iso)[:10])
        except Exception:
            return 5.0 / 365.0
        exp_close = now_ref.replace(year=exp_dt.year, month=exp_dt.month, day=exp_dt.day, hour=15, minute=30, second=0, microsecond=0)
        mins_left = max(15.0, (exp_close - now_ref).total_seconds() / 60.0)
        return float(max(_MIN_EXPIRY_T, mins_left / (365.0 * 24.0 * 60.0)))

    @staticmethod
    def _classify_strike_oi_quadrant(spot_chg_pct: float, oi_chg: int, is_call: bool) -> str:
        """Classify single-strike CE/PE ΔOI into Long Buildup / Short Covering / Short Writing / Long Unwind (`U-149`)."""
        if oi_chg == 0:
            return "NEUTRAL"
        if is_call:
            if oi_chg > 0:
                return "LONG_BUILDUP" if spot_chg_pct >= 0 else "SHORT_WRITING"
            return "SHORT_COVERING" if spot_chg_pct >= 0 else "LONG_UNWIND"
        if oi_chg > 0:
            return "SHORT_WRITING" if spot_chg_pct >= 0 else "LONG_BUILDUP"
        return "LONG_UNWIND" if spot_chg_pct >= 0 else "SHORT_COVERING"

    @staticmethod
    def enrich_and_analyze_chain(
        chain_data: Dict[str, Any],
        *,
        spot_chg_pct: float = 0.0,
        next_expiry_atm_iv: Optional[float] = None,
        r: float = 0.07,
        q: float = 0.0,
    ) -> Dict[str, Any]:
        """
        Compute institutional chain analytics: Net Dealer GEX + Flip Level (`U-147`),
        Volatility Smile / 25-Delta Skew / Term Structure (`U-146`, `U-163`),
        ATM Straddle Expected Move (`U-152`), Strike ΔOI Quadrants (`U-149`),
        Dynamic Max Pain (`U-150`), Unusual Option Activity (`U-159`), and Put-Call Parity (`U-160`).
        """
        chain = chain_data.get("chain") or []
        spot = float(chain_data.get("spot_price") or 0.0)
        if not chain or spot <= 0:
            return chain_data

        rows = sorted(chain, key=lambda x: float(x.get("strike") or 0.0))
        lot_size = int(chain_data.get("lot_size") or OptionsChainGenerator.get_lot_size(chain_data.get("symbol", ""), spot))
        dte = float(chain_data.get("days_to_expiry") or 1.0)
        T = max(_MIN_EXPIRY_T, dte / 365.0)

        gex_by_strike: List[Dict[str, Any]] = []
        total_gex_inr = 0.0
        ce_writing_oi, pe_writing_oi = 0, 0
        ce_long_oi, pe_long_oi = 0, 0
        unusual_strikes: List[Dict[str, Any]] = []
        parity_devs: List[float] = []
        synth_spots: List[float] = []

        best_25c_iv, best_25c_diff = None, 99.0
        best_25p_iv, best_25p_diff = None, 99.0

        for row in rows:
            k = float(row.get("strike") or 0.0)
            ce = row.get("CE") or {}
            pe = row.get("PE") or {}
            ce_oi = int(ce.get("openInterest") or 0)
            pe_oi = int(pe.get("openInterest") or 0)
            ce_chg = int(ce.get("oiChange") or 0)
            pe_chg = int(pe.get("oiChange") or 0)
            ce_vol = int(ce.get("volume") or 0)
            pe_vol = int(pe.get("volume") or 0)

            ce_q = OptionsChainGenerator._classify_strike_oi_quadrant(spot_chg_pct, ce_chg, is_call=True)
            pe_q = OptionsChainGenerator._classify_strike_oi_quadrant(spot_chg_pct, pe_chg, is_call=False)
            ce["oi_quadrant"] = ce_q
            pe["oi_quadrant"] = pe_q

            if ce_q == "SHORT_WRITING":
                ce_writing_oi += max(0, ce_chg)
            elif ce_q == "LONG_BUILDUP":
                ce_long_oi += max(0, ce_chg)
            if pe_q == "SHORT_WRITING":
                pe_writing_oi += max(0, pe_chg)
            elif pe_q == "LONG_BUILDUP":
                pe_long_oi += max(0, pe_chg)

            ce_g = float(ce.get("gamma") or 0.0)
            pe_g = float(pe.get("gamma") or 0.0)
            # Dealer GEX (Rs Lakhs per 1% spot move): Call OI long dealer (+Gamma), Put OI short dealer (-Gamma)
            strike_gex = (ce_oi * ce_g - pe_oi * pe_g) * lot_size * (spot ** 2) * 0.01
            total_gex_inr += strike_gex
            gex_by_strike.append({
                "strike": k,
                "net_gex_inr": round(strike_gex, 0),
                "call_gex_inr": round(ce_oi * ce_g * lot_size * (spot ** 2) * 0.01, 0),
                "put_gex_inr": round(-pe_oi * pe_g * lot_size * (spot ** 2) * 0.01, 0),
            })

            ce_delta = abs(float(ce.get("delta") or 0.0))
            pe_delta = abs(float(pe.get("delta") or 0.0))
            ce_iv = float(ce.get("impliedVolatility") or 0.0)
            pe_iv = float(pe.get("impliedVolatility") or 0.0)
            if ce_iv > 0 and abs(ce_delta - 0.25) < best_25c_diff:
                best_25c_diff = abs(ce_delta - 0.25)
                best_25c_iv = ce_iv
            if pe_iv > 0 and abs(pe_delta - 0.25) < best_25p_diff:
                best_25p_diff = abs(pe_delta - 0.25)
                best_25p_iv = pe_iv

            # Unusual activity: Vol > 3*OI on OTM/active contracts or concentrated far-OTM ΔOI (`U-159`)
            for side_name, side_obj, side_oi, side_chg, side_vol in (
                ("CE", ce, ce_oi, ce_chg, ce_vol),
                ("PE", pe, pe_oi, pe_chg, pe_vol),
            ):
                dist_pct = ((k - spot) / spot * 100.0) if side_name == "CE" else ((spot - k) / spot * 100.0)
                if (side_oi >= 1000 and side_vol >= 3 * side_oi) or (dist_pct >= 2.0 and abs(side_chg) >= max(5000, side_oi * 0.5)):
                    unusual_strikes.append({
                        "strike": k,
                        "type": side_name,
                        "volume": side_vol,
                        "open_interest": side_oi,
                        "oi_change": side_chg,
                        "vol_oi_ratio": round(side_vol / max(1, side_oi), 2),
                        "otm_pct": round(dist_pct, 2),
                        "quadrant": side_obj.get("oi_quadrant"),
                    })

            # Put-Call Parity near ATM (`|K - S| / S <= 4%`) (`U-160`)
            ce_ltp = float(ce.get("lastPrice") or 0.0)
            pe_ltp = float(pe.get("lastPrice") or 0.0)
            if abs(k - spot) / spot <= 0.04 and ce_ltp > 0 and pe_ltp > 0:
                pv_k = k * math.exp(-r * T)
                synth_spot = (ce_ltp - pe_ltp + pv_k) * math.exp(q * T)
                synth_spots.append(synth_spot)
                parity_devs.append(abs(synth_spot - spot) / spot * 100.0)

        atm_row = min(rows, key=lambda x: abs(float(x.get("strike") or 0.0) - spot))
        atm_ce = atm_row.get("CE") or {}
        atm_pe = atm_row.get("PE") or {}
        atm_iv = round(
            ((float(atm_ce.get("impliedVolatility") or 0.0) + float(atm_pe.get("impliedVolatility") or 0.0)) / 2.0)
            or float(chain_data.get("effective_iv") or 15.0),
            2,
        )
        atm_straddle = round(float(atm_ce.get("lastPrice") or 0.0) + float(atm_pe.get("lastPrice") or 0.0), 2)
        implied_move_pct = round((atm_straddle / spot) * 100.0, 2) if spot > 0 else 0.0

        skew_25d = round((best_25p_iv or atm_iv) - (best_25c_iv or atm_iv), 2)
        wing_curv = round(((best_25p_iv or atm_iv) + (best_25c_iv or atm_iv)) * 0.5 - atm_iv, 2)
        term_spread = round(atm_iv - float(next_expiry_atm_iv), 2) if (next_expiry_atm_iv and next_expiry_atm_iv > 0) else 0.0
        term_regime = "BACKWARDATION_STRESS" if term_spread > 1.25 else ("CONTANGO_CALM" if term_spread < -0.5 else "FLAT")

        # Estimate Gamma Flip trigger price where cumulative strike-weighted GEX flips sign (`U-147`)
        gamma_flip = spot
        cum = 0.0
        prev_cum = None
        prev_k = None
        for g_row in gex_by_strike:
            cum += g_row["net_gex_inr"]
            if prev_cum is not None and ((prev_cum < 0 <= cum) or (prev_cum > 0 >= cum)):
                gamma_flip = float(g_row["strike"] if abs(cum) < abs(prev_cum) else (prev_k or g_row["strike"]))
                break
            prev_cum = cum
            prev_k = g_row["strike"]

        step = OptionsChainGenerator.get_step_size(chain_data.get("symbol", ""), spot)
        mp = float(chain_data.get("max_pain") or atm_row.get("strike") or spot)
        median_parity_err = round(float(np.median(parity_devs)), 3) if parity_devs else 0.0

        unusual_strikes.sort(key=lambda u: (u["vol_oi_ratio"], abs(u["oi_change"])), reverse=True)

        flow_regime = (
            "BULLISH_PUT_WRITING"
            if pe_writing_oi > ce_writing_oi * 1.2
            else ("BEARISH_CALL_WRITING" if ce_writing_oi > pe_writing_oi * 1.2 else "BALANCED_FLOW")
        )

        out = dict(chain_data)
        out["gex"] = {
            "net_gex_inr": round(total_gex_inr, 0),
            "gex_regime": "POSITIVE_GAMMA_PIN" if total_gex_inr >= 0 else "NEGATIVE_GAMMA_EXPANSION",
            "gamma_flip_level": round(gamma_flip, 2),
            "by_strike": gex_by_strike,
        }
        out["volatility_surface"] = {
            "atm_iv": atm_iv,
            "iv_25d_call": round(best_25c_iv, 2) if best_25c_iv is not None else atm_iv,
            "iv_25d_put": round(best_25p_iv, 2) if best_25p_iv is not None else atm_iv,
            "skew_25d": skew_25d,
            "wing_curvature": wing_curv,
            "term_spread": term_spread,
            "term_regime": term_regime,
            "atm_straddle_inr": atm_straddle,
            "implied_move_pct": implied_move_pct,
        }
        out["oi_flow_summary"] = {
            "flow_regime": flow_regime,
            "ce_short_writing_oi": ce_writing_oi,
            "pe_short_writing_oi": pe_writing_oi,
            "ce_long_buildup_oi": ce_long_oi,
            "pe_long_buildup_oi": pe_long_oi,
        }
        out["max_pain_pin_band"] = {
            "lower": round(mp - step, 2),
            "max_pain": round(mp, 2),
            "upper": round(mp + step, 2),
        }
        out["put_call_parity"] = {
            "synthetic_spot": round(float(np.median(synth_spots)), 2) if synth_spots else round(spot, 2),
            "median_deviation_pct": median_parity_err,
            "parity_ok": median_parity_err <= 0.75,
        }
        out["unusual_activity"] = unusual_strikes[:8]
        return out

    @staticmethod
    def calculate_fno_statutory_charges(
        legs: List[Dict[str, Any]],
        *,
        lot_size: int,
        lots: int = 1,
        instrument_type: str = "OPT",
        r: float = 0.0,
    ) -> Dict[str, Any]:
        """
        Accurate Indian NSE F&O Statutory Cost & Brokerage Calculator (`U-157`):
        - Brokerage: ₹20 flat per executed leg order
        - NSE Exchange Fee: `0.03503%` on Options premium turnover (`0.00173%` Futures)
        - STT: `0.10%` on Sell Options premium (`0.02%` Futures sell)
        - SEBI: `₹10 / Crore` (`0.0001%`)
        - Stamp Duty: `0.003%` on Buy Options (`0.002%` Buy Futures)
        - GST: `18%` on Brokerage + Exchange + SEBI
        """
        qty = max(1, int(lot_size or 1)) * max(1, int(lots or 1))
        is_fut = instrument_type.upper().startswith("FUT")
        buy_val = 0.0
        sell_val = 0.0
        n_orders = max(1, len(legs or []))

        for leg in (legs or []):
            px = max(0.0, float(leg.get("price") or leg.get("entry_price") or 0.0))
            leg_lots = max(1, int(leg.get("lots") or lots or 1))
            leg_qty = max(1, int(leg.get("lot_size") or lot_size or 1)) * leg_lots
            act = str(leg.get("action") or "BUY").upper()
            val = px * leg_qty
            if act == "SELL":
                sell_val += val
            else:
                buy_val += val

        turnover = buy_val + sell_val
        brokerage = 20.0 * n_orders
        exch_rate = 0.0000173 if is_fut else 0.0003503
        stt_rate = 0.0002 if is_fut else 0.001
        stamp_rate = 0.00002 if is_fut else 0.00003

        exchange_txn = round(turnover * exch_rate, 2)
        stt = round(sell_val * stt_rate, 2)
        sebi = round(turnover * 0.000001, 2)
        stamp_duty = round(buy_val * stamp_rate, 2)
        gst = round((brokerage + exchange_txn + sebi) * 0.18, 2)
        total = round(brokerage + exchange_txn + stt + sebi + stamp_duty + gst, 2)

        return {
            "orders": n_orders,
            "quantity": qty,
            "turnover_inr": round(turnover, 2),
            "brokerage_inr": round(brokerage, 2),
            "exchange_txn_inr": exchange_txn,
            "stt_inr": stt,
            "sebi_inr": sebi,
            "stamp_duty_inr": stamp_duty,
            "gst_inr": gst,
            "total_inr": total,
        }

    @staticmethod
    def estimate_fno_margin(
        legs: List[Dict[str, Any]],
        *,
        spot_price: float,
        lot_size: int,
        lots: int = 1,
        vix: float = 15.0,
    ) -> Dict[str, Any]:
        """SPAN + Exposure margin estimator recognizing defined-risk spreads vs naked short exposure (`U-158`)."""
        qty = max(1, int(lot_size or 1)) * max(1, int(lots or 1))
        notional = max(0.0, float(spot_price)) * qty
        sell_ce = [lg for lg in (legs or []) if str(lg.get("action")).upper() == "SELL" and str(lg.get("type")).upper() == "CE"]
        buy_ce = [lg for lg in (legs or []) if str(lg.get("action")).upper() == "BUY" and str(lg.get("type")).upper() == "CE"]
        sell_pe = [lg for lg in (legs or []) if str(lg.get("action")).upper() == "SELL" and str(lg.get("type")).upper() == "PE"]
        buy_pe = [lg for lg in (legs or []) if str(lg.get("action")).upper() == "BUY" and str(lg.get("type")).upper() == "PE"]

        net_debit = sum(
            (float(lg.get("price") or 0.0) * (1 if str(lg.get("action")).upper() == "BUY" else -1))
            for lg in (legs or [])
        ) * qty

        has_shorts = bool(sell_ce or sell_pe)
        is_ce_hedged = bool(not sell_ce or len(buy_ce) >= len(sell_ce))
        is_pe_hedged = bool(not sell_pe or len(buy_pe) >= len(sell_pe))

        if not has_shorts:
            margin_inr = max(0.0, net_debit)
            mode = "PREMIUM_DEBIT_ONLY"
        elif is_ce_hedged and is_pe_hedged:
            # Defined-risk spread margin = max wing width * qty + small buffer (huge margin benefit over naked!)
            ce_width = abs(max([float(x["strike"]) for x in buy_ce] or [0]) - min([float(x["strike"]) for x in sell_ce] or [0])) if sell_ce else 0.0
            pe_width = abs(max([float(x["strike"]) for x in sell_pe] or [0]) - min([float(x["strike"]) for x in buy_pe] or [0])) if sell_pe else 0.0
            max_wing = max(ce_width, pe_width) * qty
            net_credit = max(0.0, -net_debit)
            margin_inr = max(max_wing - net_credit, notional * 0.035) * (1.08 if vix >= 20.0 else 1.0)
            mode = "HEDGED_SPREAD_SPAN_BENEFIT"
        else:
            short_count = len(sell_ce) + len(sell_pe)
            vol_mult = 0.14 if vix < 16.0 else (0.18 if vix < 22.0 else 0.24)
            margin_inr = notional * vol_mult * min(2.0, short_count * 0.85)
            mode = "NAKED_SHORT_SPAN_EXPOSURE"

        naked_ref = max(margin_inr, notional * 0.14) if has_shorts else margin_inr
        benefit_inr = max(0.0, naked_ref - margin_inr)
        return {
            "margin_mode": mode,
            "estimated_margin_inr": round(margin_inr, 0),
            "naked_margin_equivalent_inr": round(naked_ref, 0),
            "hedge_margin_benefit_inr": round(benefit_inr, 0),
            "net_premium_flow_inr": round(-net_debit, 2),  # +ve = net credit received
        }

    @staticmethod
    def compute_multi_leg_payoff(
        *,
        spot_price: float,
        legs: List[Dict[str, Any]],
        days_to_expiry: int = 5,
        iv_pct: float = 15.0,
        lot_size: int = 50,
        lots: int = 1,
        r: float = 0.07,
        q: float = 0.0,
        steps: int = 41,
    ) -> Dict[str, Any]:
        """
        Compute complete `PnL(Spot, Time, IV)` payoff curve, breakevens, max profit/loss,
        portfolio Greeks & IV-crush scenarios across arbitrary up to 4-8 leg strategies (`U-153`, `U-164`).
        """
        if spot_price <= 0 or not legs:
            return {"points": [], "breakevens": [], "max_profit_inr": 0.0, "max_loss_inr": 0.0, "portfolio_greeks": {}}

        qty_base = max(1, int(lot_size or 1)) * max(1, int(lots or 1))
        strikes = [float(lg.get("strike") or spot_price) for lg in legs]
        lo_s = min(min(strikes) * 0.90, spot_price * 0.86)
        hi_s = max(max(strikes) * 1.10, spot_price * 1.14)
        grid = np.linspace(lo_s, hi_s, max(15, steps))

        sigma = max(0.05, float(iv_pct or 15.0) / 100.0)
        T_now = max(_MIN_EXPIRY_T, float(max(0, days_to_expiry)) / 365.0) if days_to_expiry > 0 else _MIN_EXPIRY_T
        sigma_crush = max(0.05, sigma - 0.02)

        net_delta = net_gamma = net_theta = net_vega = net_charm = net_vanna = 0.0
        for lg in legs:
            side_sign = 1.0 if str(lg.get("action") or "BUY").upper() == "BUY" else -1.0
            opt_t = str(lg.get("type") or "CE").upper()
            k = float(lg.get("strike") or spot_price)
            leg_qty = qty_base * max(1, int(lg.get("ratio") or 1))
            g = BlackScholesEngine.calculate_greeks(spot_price, k, T_now, r, sigma, is_call=(opt_t == "CE"), q=q)
            net_delta += side_sign * g["delta"] * leg_qty
            net_gamma += side_sign * g["gamma"] * leg_qty
            net_theta += side_sign * g["theta"] * leg_qty
            net_vega += side_sign * g["vega"] * leg_qty
            net_charm += side_sign * g["charm"] * leg_qty
            net_vanna += side_sign * g["vanna"] * leg_qty

        points: List[Dict[str, float]] = []
        expiry_pnls: List[float] = []
        for s_pt in grid:
            s_val = float(s_pt)
            pnl_exp = 0.0
            pnl_today = 0.0
            pnl_crush = 0.0
            for lg in legs:
                act_sign = 1.0 if str(lg.get("action") or "BUY").upper() == "BUY" else -1.0
                opt_t = str(lg.get("type") or "CE").upper()
                k = float(lg.get("strike") or spot_price)
                entry_p = float(lg.get("price") or 0.0)
                leg_qty = qty_base * max(1, int(lg.get("ratio") or 1))
                intr = max(0.0, s_val - k) if opt_t == "CE" else max(0.0, k - s_val)
                val_now = (
                    BlackScholesEngine.call_price(s_val, k, T_now, r, sigma, q=q)
                    if opt_t == "CE"
                    else BlackScholesEngine.put_price(s_val, k, T_now, r, sigma, q=q)
                )
                val_crush = (
                    BlackScholesEngine.call_price(s_val, k, T_now, r, sigma_crush, q=q)
                    if opt_t == "CE"
                    else BlackScholesEngine.put_price(s_val, k, T_now, r, sigma_crush, q=q)
                )
                pnl_exp += act_sign * (intr - entry_p) * leg_qty
                pnl_today += act_sign * (val_now - entry_p) * leg_qty
                pnl_crush += act_sign * (val_crush - entry_p) * leg_qty

            expiry_pnls.append(pnl_exp)
            points.append({
                "spot": round(s_val, 2),
                "expiry_pnl": round(pnl_exp, 2),
                "t0_pnl": round(pnl_today, 2),
                "iv_crush_pnl": round(pnl_crush, 2),
            })

        breakevens: List[float] = []
        for i in range(1, len(points)):
            p0, p1 = points[i - 1]["expiry_pnl"], points[i]["expiry_pnl"]
            if (p0 < 0 <= p1) or (p0 > 0 >= p1):
                s0, s1 = points[i - 1]["spot"], points[i]["spot"]
                frac = abs(p0) / max(1e-9, abs(p0) + abs(p1))
                breakevens.append(round(s0 + frac * (s1 - s0), 2))

        charges = OptionsChainGenerator.calculate_fno_statutory_charges(legs, lot_size=lot_size, lots=lots)
        margin = OptionsChainGenerator.estimate_fno_margin(legs, spot_price=spot_price, lot_size=lot_size, lots=lots, vix=iv_pct)
        return {
            "spot_price": round(spot_price, 2),
            "days_to_expiry": int(days_to_expiry),
            "iv_pct": round(iv_pct, 2),
            "lot_size": lot_size,
            "lots": lots,
            "points": points,
            "breakevens": breakevens,
            "max_profit_inr": round(max(expiry_pnls), 2),
            "max_loss_inr": round(min(expiry_pnls), 2),
            "portfolio_greeks": {
                "delta": round(net_delta, 2),
                "gamma": round(net_gamma, 4),
                "theta_per_day": round(net_theta, 2),
                "vega": round(net_vega, 2),
                "charm": round(net_charm, 4),
                "vanna": round(net_vanna, 3),
            },
            "charges": charges,
            "margin": margin,
        }

    @staticmethod
    def generate_chain(
        symbol: str,
        spot_price: float,
        current_vix: float = 15.0,
        expiry_date: Optional[str] = None,
        dividend_yield: float = 0.0,
    ):
        if spot_price <= 0:
            return {
                "symbol": symbol,
                "spot_price": 0.0,
                "expiry_date": "",
                "days_to_expiry": 0,
                "pcr": 1.0,
                "max_pain": 0,
                "chain": [],
                "lot_size": OptionsChainGenerator.get_lot_size(symbol),
            }
            
        step = OptionsChainGenerator.get_step_size(symbol, spot_price)
        atm_strike = round(spot_price / step) * step
        
        # Generate 15 strikes ITM, 1 ATM, 15 strikes OTM (31 strikes total)
        strikes = [atm_strike + (i * step) for i in range(-15, 16)]
        
        # Indian risk-free rate approx 7%
        r = 0.07 
        
        # Holiday-aware exchange expiry schedule (`U-142`, `U-154`, `U-168`)
        from backend.services.expiry_calendar import compute_expiry_schedule
        sched = compute_expiry_schedule(symbol)
        avail_expiries = [
            x for x in (
                sched.get("active_expiry"),
                sched.get("next_weekly_expiry"),
                sched.get("next_monthly_expiry"),
                sched.get("following_monthly_expiry"),
            ) if x
        ]
        avail_expiries = list(dict.fromkeys(avail_expiries))
        expiry_iso = str(expiry_date) if (expiry_date and expiry_date in avail_expiries) else str(sched["active_expiry"])
        try:
            days_ahead = max(0, (date.fromisoformat(expiry_iso[:10]) - date.today()).days)
        except Exception:
            days_ahead = int(sched["dte_active"])
        T = OptionsChainGenerator.compute_expiry_time_years(expiry_iso) if days_ahead == 0 else max(_MIN_EXPIRY_T, days_ahead / 365.0)
        
        chain = []
        sym_clean = str(symbol or "").upper().strip()
        spot_bucket = int(round(spot_price / max(step * 0.5, 1.0)))
        for K in strikes:
            # Introduce IV skew (OTM puts have higher IV, OTM calls slightly lower)
            moneyness = K / spot_price
            iv_skew = (1 - moneyness) * 0.15 
            sigma_call = max(0.1, (current_vix / 100.0) + (iv_skew if K > spot_price else iv_skew * 0.5))
            sigma_put = max(0.1, (current_vix / 100.0) + (iv_skew if K < spot_price else iv_skew * 0.5))
            
            call_data = BlackScholesEngine.calculate_greeks(spot_price, K, T, r, sigma_call, is_call=True, q=dividend_yield)
            put_data = BlackScholesEngine.calculate_greeks(spot_price, K, T, r, sigma_put, is_call=False, q=dividend_yield)
            
            # Deterministic synthetic OI model based on proximity to ATM and strike rounding
            base_oi = 1000000 if K == atm_strike else 500000 / (abs(K - atm_strike) / step + 1)
            if K % (step * 2) == 0: base_oi *= 1.5 # Round number bias
            ce_h = int(hashlib.md5(f"CE:{sym_clean}:{K}:{spot_bucket}".encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
            pe_h = int(hashlib.md5(f"PE:{sym_clean}:{K}:{spot_bucket}".encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
            ce_mult = 0.8 + (0.4 * ce_h)
            pe_mult = 0.8 + (0.4 * pe_h)
            call_oi = int(base_oi * ce_mult * (1.2 if K >= spot_price else 0.4))
            put_oi = int(base_oi * pe_mult * (1.2 if K <= spot_price else 0.4))
            call_chg = int(call_oi * (ce_h - 0.45) * 0.12)
            put_chg = int(put_oi * (pe_h - 0.45) * 0.12)
            ce_px = call_data["premium"]
            pe_px = put_data["premium"]
            
            chain.append({
                "strike": K,
                "CE": {
                    "lastPrice": ce_px,
                    "bid": round(max(0.05, ce_px * 0.992), 2),
                    "ask": round(max(0.10, ce_px * 1.008), 2),
                    "volume": int(call_oi * 0.35),
                    "openInterest": call_oi,
                    "oiChange": call_chg,
                    "impliedVolatility": round(sigma_call * 100, 2),
                    "delta": call_data["delta"],
                    "gamma": call_data["gamma"],
                    "theta": call_data["theta"],
                    "vega": call_data["vega"],
                    "rho": call_data["rho"],
                    "vanna": call_data["vanna"],
                    "charm": call_data["charm"],
                    "vomma": call_data["vomma"],
                },
                "PE": {
                    "lastPrice": pe_px,
                    "bid": round(max(0.05, pe_px * 0.992), 2),
                    "ask": round(max(0.10, pe_px * 1.008), 2),
                    "volume": int(put_oi * 0.35),
                    "openInterest": put_oi,
                    "oiChange": put_chg,
                    "impliedVolatility": round(sigma_put * 100, 2),
                    "delta": put_data["delta"],
                    "gamma": put_data["gamma"],
                    "theta": put_data["theta"],
                    "vega": put_data["vega"],
                    "rho": put_data["rho"],
                    "vanna": put_data["vanna"],
                    "charm": put_data["charm"],
                    "vomma": put_data["vomma"],
                }
            })
            
        # Calculate Max Pain and PCR
        total_ce_oi = sum(r["CE"]["openInterest"] for r in chain)
        total_pe_oi = sum(r["PE"]["openInterest"] for r in chain)
        pcr = round(total_pe_oi / total_ce_oi, 2) if total_ce_oi > 0 else 1.0
        
        # Max Pain logic (strike where option buyers lose max value)
        min_pain = float('inf')
        max_pain_strike = atm_strike
        for row in chain:
            strike = row["strike"]
            pain = 0
            for r_row in chain:
                if strike > r_row["strike"]:
                    pain += (strike - r_row["strike"]) * r_row["CE"]["openInterest"]
                if strike < r_row["strike"]:
                    pain += (r_row["strike"] - strike) * r_row["PE"]["openInterest"]
            if pain < min_pain:
                min_pain = pain
                max_pain_strike = strike

        lot_size = OptionsChainGenerator.get_lot_size(symbol, spot_price=spot_price)

        base_chain = {
            "symbol": symbol,
            "spot_price": round(spot_price, 2),
            "expiry_date": expiry_iso,
            "available_expiries": avail_expiries,
            "days_to_expiry": max(1, days_ahead),
            "holiday_shifted": bool(sched.get("holiday_shifted")),
            "pcr": pcr,
            "max_pain": max_pain_strike,
            "lot_size": lot_size,
            "is_simulated_chain": True,
            "chain_source": "Black-Scholes Modeled Chain",
            "chain": chain
        }
        return OptionsChainGenerator.enrich_and_analyze_chain(base_chain, q=dividend_yield)

    @staticmethod
    def _pick_strike_by_delta(chain: List[dict], side: str, target_abs_delta: float, fallback_idx: int) -> int:
        """Select strike index closest to target |Delta| (`0.22` short / `0.58` long) instead of hardcoded ±2 steps (`U-165`)."""
        best_idx = fallback_idx
        best_diff = 999.0
        for i, r in enumerate(chain):
            s_obj = r.get(side) or {}
            px = float(s_obj.get("lastPrice") or 0.0)
            d = abs(float(s_obj.get("delta") or 0.0))
            if px <= 0.05 or d <= 0.0:
                continue
            diff = abs(d - target_abs_delta)
            if diff < best_diff:
                best_diff = diff
                best_idx = i
        return best_idx

    @staticmethod
    def recommend_strategy(
        chain_data: dict,
        action: str,
        score: float,
        vix: float,
        *,
        ivr: Optional[float] = None,
        prob_vol_exp: Optional[float] = None,
        term_backwardation: bool = False,
        chartist_context: Optional[dict] = None,
    ) -> dict | None:
        """
        Delta-Targeted & Volatility-Edge Options Strategy Recommender (`U-152`, `U-163`, `U-165`).
        Selects 0.22-0.25 Delta credit shorts / 0.55-0.65 Delta debit longs, and enforces
        protective defined-risk Debit spreads under VIX term backwardation.
        """
        if not isinstance(chain_data, dict):
            return None

        spot = chain_data.get("spot_price", 0)
        chain = chain_data.get("chain", [])
        if not chain or len(chain) < 5 or spot <= 0:
            return None

        symbol = chain_data.get("symbol", "")
        lot_size = chain_data.get("lot_size") or OptionsChainGenerator.get_lot_size(symbol, spot_price=spot)
        chain = sorted(chain, key=lambda x: x["strike"])

        atm_row = min(chain, key=lambda x: abs(x["strike"] - spot))
        atm_idx = chain.index(atm_row)

        # Volatility-edge routing (`U-152`, `U-163`): avoid naked/short premium under backwardation
        eff_ivr = float(ivr) if ivr is not None else ((vix - 10.5) / 18.5) * 100.0
        high_iv = (not term_backwardation) and (vix > 18.0 or eff_ivr >= 65.0)
        squeeze_on = bool(((chartist_context or {}).get("pro_indicators") or {}).get("squeeze", {}).get("squeeze_on"))
        cheap_vol_breakout = (not high_iv) and ((eff_ivr <= 35.0 and (prob_vol_exp or 0.5) >= 0.62) or term_backwardation or squeeze_on)
        ch_data = (chartist_context or {}).get("channel") or {}
        ch_upper = float(ch_data.get("upper_now") or 0.0)
        ch_lower = float(ch_data.get("lower_now") or 0.0)

        strategy_name = ""
        legs = []
        max_profit = 0.0
        max_loss = 0.0
        breakeven: Any = 0.0
        reasoning = ""

        if action == "BUY":
            if high_iv:
                strategy_name = "Bull Put Spread (Credit)"
                sell_idx = max(2, min(len(chain) - 1, OptionsChainGenerator._pick_strike_by_delta(chain, "PE", 0.25, atm_idx)))
                buy_idx = max(0, sell_idx - 2)
                if buy_idx == sell_idx and buy_idx > 0:
                    buy_idx -= 1
                sell_put = chain[sell_idx]
                buy_put = chain[buy_idx]
                credit = max(0.0, sell_put["PE"]["lastPrice"] - buy_put["PE"]["lastPrice"])
                spread = abs(sell_put["strike"] - buy_put["strike"])
                max_profit = credit * lot_size
                max_loss = (spread - credit) * lot_size if spread > credit else 0.0
                breakeven = sell_put["strike"] - credit
                legs = [
                    {"action": "SELL", "type": "PE", "strike": sell_put["strike"], "price": sell_put["PE"]["lastPrice"]},
                    {"action": "BUY", "type": "PE", "strike": buy_put["strike"], "price": buy_put["PE"]["lastPrice"]},
                ]
                reasoning = (
                    f"BULLISH (Score {score}) with elevated IV/IVR ({eff_ivr:.0f}): "
                    f"Selling ~0.25Δ {sell_put['strike']} PE / Buying {buy_put['strike']} PE Credit Spread (Lot: {lot_size})."
                )
            else:
                strategy_name = "Bull Call Spread (Debit)"
                buy_idx = max(0, min(len(chain) - 2, OptionsChainGenerator._pick_strike_by_delta(chain, "CE", 0.58, atm_idx)))
                sell_idx = max(buy_idx + 1, min(len(chain) - 1, OptionsChainGenerator._pick_strike_by_delta(chain, "CE", 0.25, buy_idx + 2)))
                if ch_upper > spot:
                    ch_sell_idx = min(range(len(chain)), key=lambda i: abs(chain[i]["strike"] - ch_upper))
                    if ch_sell_idx > buy_idx:
                        sell_idx = ch_sell_idx
                buy_call = chain[buy_idx]
                sell_call = chain[sell_idx]
                debit = max(0.0, buy_call["CE"]["lastPrice"] - sell_call["CE"]["lastPrice"])
                spread = abs(sell_call["strike"] - buy_call["strike"])
                max_loss = debit * lot_size
                max_profit = (spread - debit) * lot_size if spread > debit else 0.0
                breakeven = buy_call["strike"] + debit
                legs = [
                    {"action": "BUY", "type": "CE", "strike": buy_call["strike"], "price": buy_call["CE"]["lastPrice"]},
                    {"action": "SELL", "type": "CE", "strike": sell_call["strike"], "price": sell_call["CE"]["lastPrice"]},
                ]
                reasoning = (
                    f"BULLISH (Score {score}) with favorable vol-debit profile: "
                    f"Buying ~0.58Δ {buy_call['strike']} CE / Selling {sell_call['strike']} CE Debit Spread (Lot: {lot_size})."
                )

        elif action == "SELL":
            if high_iv:
                strategy_name = "Bear Call Spread (Credit)"
                sell_idx = max(0, min(len(chain) - 2, OptionsChainGenerator._pick_strike_by_delta(chain, "CE", 0.25, atm_idx)))
                buy_idx = min(len(chain) - 1, sell_idx + 2)
                if buy_idx == sell_idx and buy_idx < len(chain) - 1:
                    buy_idx += 1
                sell_call = chain[sell_idx]
                buy_call = chain[buy_idx]
                credit = max(0.0, sell_call["CE"]["lastPrice"] - buy_call["CE"]["lastPrice"])
                spread = abs(buy_call["strike"] - sell_call["strike"])
                max_profit = credit * lot_size
                max_loss = (spread - credit) * lot_size if spread > credit else 0.0
                breakeven = sell_call["strike"] + credit
                legs = [
                    {"action": "SELL", "type": "CE", "strike": sell_call["strike"], "price": sell_call["CE"]["lastPrice"]},
                    {"action": "BUY", "type": "CE", "strike": buy_call["strike"], "price": buy_call["CE"]["lastPrice"]},
                ]
                reasoning = (
                    f"BEARISH (Score {score}) with elevated IV/IVR ({eff_ivr:.0f}): "
                    f"Selling ~0.25Δ {sell_call['strike']} CE / Buying {buy_call['strike']} CE Credit Spread (Lot: {lot_size})."
                )
            else:
                strategy_name = "Bear Put Spread (Debit)"
                buy_idx = max(1, min(len(chain) - 1, OptionsChainGenerator._pick_strike_by_delta(chain, "PE", 0.58, atm_idx)))
                sell_idx = min(buy_idx - 1, max(0, OptionsChainGenerator._pick_strike_by_delta(chain, "PE", 0.25, buy_idx - 2)))
                if 0 < ch_lower < spot:
                    ch_sell_idx = min(range(len(chain)), key=lambda i: abs(chain[i]["strike"] - ch_lower))
                    if ch_sell_idx < buy_idx:
                        sell_idx = ch_sell_idx
                buy_put = chain[buy_idx]
                sell_put = chain[sell_idx]
                debit = max(0.0, buy_put["PE"]["lastPrice"] - sell_put["PE"]["lastPrice"])
                spread = abs(buy_put["strike"] - sell_put["strike"])
                max_loss = debit * lot_size
                max_profit = (spread - debit) * lot_size if spread > debit else 0.0
                breakeven = buy_put["strike"] - debit
                legs = [
                    {"action": "BUY", "type": "PE", "strike": buy_put["strike"], "price": buy_put["PE"]["lastPrice"]},
                    {"action": "SELL", "type": "PE", "strike": sell_put["strike"], "price": sell_put["PE"]["lastPrice"]},
                ]
                reasoning = (
                    f"BEARISH (Score {score}) with debit vol structure: "
                    f"Buying ~0.58Δ {buy_put['strike']} PE / Selling {sell_put['strike']} PE Debit Spread (Lot: {lot_size})."
                )
        elif cheap_vol_breakout:
            strategy_name = "Long ATM Straddle (Volatility Breakout)"
            atm = chain[atm_idx]
            ce_p = float(atm["CE"]["lastPrice"])
            pe_p = float(atm["PE"]["lastPrice"])
            debit = ce_p + pe_p
            max_loss = debit * lot_size
            max_profit = max(max_loss * 2.5, spot * 0.06 * lot_size)
            breakeven = f"{atm['strike'] - debit:.2f} / {atm['strike'] + debit:.2f}"
            legs = [
                {"action": "BUY", "type": "CE", "strike": atm["strike"], "price": ce_p},
                {"action": "BUY", "type": "PE", "strike": atm["strike"], "price": pe_p},
            ]
            reasoning = (
                f"Low IVR ({eff_ivr:.0f}) + ML Vol Expansion ({(prob_vol_exp or 0.65)*100:.0f}%): "
                f"Long ATM {atm['strike']} Straddle targets gamma expansion beyond ±{debit:.1f} pts."
            )
        else:
            strategy_name = "Iron Condor (Neutral)"
            sell_call_idx = max(atm_idx + 1, min(len(chain) - 3, OptionsChainGenerator._pick_strike_by_delta(chain, "CE", 0.22, atm_idx + 2)))
            buy_call_idx = min(len(chain) - 1, sell_call_idx + 2)
            sell_put_idx = min(atm_idx - 1, max(2, OptionsChainGenerator._pick_strike_by_delta(chain, "PE", 0.22, atm_idx - 2)))
            buy_put_idx = max(0, sell_put_idx - 2)

            sell_call = chain[sell_call_idx]
            buy_call = chain[buy_call_idx]
            sell_put = chain[sell_put_idx]
            buy_put = chain[buy_put_idx]

            credit = max(0.0, (sell_call["CE"]["lastPrice"] + sell_put["PE"]["lastPrice"]) - (buy_call["CE"]["lastPrice"] + buy_put["PE"]["lastPrice"]))
            spread_call = abs(buy_call["strike"] - sell_call["strike"])
            spread_put = abs(sell_put["strike"] - buy_put["strike"])
            max_spread = max(spread_call, spread_put)

            max_profit = credit * lot_size
            max_loss = (max_spread - credit) * lot_size if max_spread > credit else 0.0
            breakeven = f"{sell_put['strike'] - credit:.2f} to {sell_call['strike'] + credit:.2f}"
            legs = [
                {"action": "SELL", "type": "CE", "strike": sell_call["strike"], "price": sell_call["CE"]["lastPrice"]},
                {"action": "BUY", "type": "CE", "strike": buy_call["strike"], "price": buy_call["CE"]["lastPrice"]},
                {"action": "SELL", "type": "PE", "strike": sell_put["strike"], "price": sell_put["PE"]["lastPrice"]},
                {"action": "BUY", "type": "PE", "strike": buy_put["strike"], "price": buy_put["PE"]["lastPrice"]},
            ]
            reasoning = (
                f"NEUTRAL (Score {score}): Delta-targeted ~0.22Δ Short Strangle Wings "
                f"({sell_put['strike']} PE / {sell_call['strike']} CE) defined via Iron Condor (Lot: {lot_size})."
            )

        margin_info = OptionsChainGenerator.estimate_fno_margin(legs, spot_price=spot, lot_size=lot_size, vix=vix)
        charges_info = OptionsChainGenerator.calculate_fno_statutory_charges(legs, lot_size=lot_size)
        return {
            "name": strategy_name,
            "lot_size": lot_size,
            "max_profit_per_lot": round(max_profit, 2),
            "max_loss_per_lot": round(max_loss, 2),
            "breakeven": breakeven if isinstance(breakeven, str) else round(breakeven, 2),
            "reasoning": reasoning,
            "legs": legs,
            "margin": margin_info,
            "statutory_breakdown": charges_info,
        }

options_engine = OptionsChainGenerator()
