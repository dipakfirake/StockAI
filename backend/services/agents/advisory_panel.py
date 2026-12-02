"""
Module 2: Multi-Discipline Professional Advisory Panel (< 5 ms/stock, 0 Groq Quota).

Combines four distinct financial & forensic domain analysts alongside ML/DL scores:
  1. CAForensicDesk       — ROE/ROCE, Debt/Equity, Current Ratio, EBITDA & Cash-Quality
  2. CFAValuationDesk     — P/E, Forward P/E Acceleration, PEG, Earnings Yield vs 7% G-Sec
  3. RiskAnalystDesk      — Historical 95% VaR / CVaR, COVID/Inflation -3σ Stress & Gap Hazard
  4. SecurityAnalystDesk  — Operator Circuit/Pump Traps, Delivery Conviction & Event Risk
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional
import numpy as np


def _sf(val: Any, default: float = 0.0) -> float:
    try:
        v = float(val)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


def evaluate_ca_forensic(info: Dict[str, Any]) -> Dict[str, Any]:
    """CA Forensic Financial Statement & Solvency Assessment."""
    roe = _sf(info.get("roe"))
    roce = _sf(info.get("roce") or info.get("roa"))
    de = _sf(info.get("debt_to_equity"))
    cur_ratio = _sf(info.get("current_ratio"))
    rev_growth = _sf(info.get("revenue_growth"))
    ebitda = _sf(info.get("ebitda"))

    score = 55.0
    flags: List[str] = []
    strengths: List[str] = []

    if roe >= 0.18:
        score += 15.0
        strengths.append(f"Strong ROE ({roe * 100:.1f}%)")
    elif roe >= 0.12:
        score += 8.0
    elif roe < 0.0:
        score -= 18.0
        flags.append(f"Negative ROE ({roe * 100:.1f}%)")

    if roce >= 0.15:
        score += 12.0
        strengths.append(f"Efficient ROCE ({roce * 100:.1f}%)")
    elif roce < 0.0:
        score -= 12.0
        flags.append("Negative Capital Efficiency")

    if de > 2.0:
        score -= 18.0
        flags.append(f"High Debt Hazard (D/E {de:.2f}x)")
    elif de > 1.2:
        score -= 7.0
        flags.append(f"Moderate Leverage (D/E {de:.2f}x)")
    elif de <= 0.5:
        score += 10.0
        strengths.append(f"Conservative Debt (D/E {de:.2f}x)")

    if 0.0 < cur_ratio < 1.0:
        score -= 12.0
        flags.append(f"Working-Capital Crunch (CR {cur_ratio:.2f})")
    elif cur_ratio >= 1.5:
        score += 6.0

    if ebitda < 0:
        score -= 15.0
        flags.append("Negative Operating EBITDA")
    elif ebitda > 0 and rev_growth >= 0.12:
        score += 6.0

    score = round(max(0.0, min(100.0, score)), 1)
    grade = "A+" if score >= 85 else "A" if score >= 75 else "B" if score >= 60 else "C" if score >= 45 else "F"
    verdict = "PASS" if score >= 60.0 else ("CAUTION" if score >= 42.0 else "FAIL")
    return {
        "analyst": "CA_Forensic",
        "grade": grade,
        "verdict": verdict,
        "score": score,
        "strengths": strengths[:3],
        "red_flags": flags[:3],
    }


def evaluate_cfa_valuation(info: Dict[str, Any], indicators: Dict[str, Any], macro_regime: str) -> Dict[str, Any]:
    """CFA Equity Valuation, Earnings Yield vs 10Y G-Sec (7%), & Factor Assessment."""
    pe = _sf(info.get("pe_ratio"))
    fwd_pe = _sf(info.get("forward_pe"))
    rev_growth = _sf(info.get("revenue_growth"))
    rs_20d = _sf(indicators.get("rs_momentum_20d"))

    score = 52.0
    notes: List[str] = []
    risk_free_pct = 7.0

    earnings_yield = (100.0 / pe) if pe > 0 else 0.0
    erp = earnings_yield - risk_free_pct

    if 0 < pe <= 18.0:
        score += 18.0
        notes.append(f"Attractive Multiple (P/E {pe:.1f}x)")
    elif 18.0 < pe <= 32.0:
        score += 10.0
        notes.append(f"Reasonable GARP Multiple (P/E {pe:.1f}x)")
    elif pe > 65.0:
        score -= 14.0
        notes.append(f"Stretched Multiple (P/E {pe:.1f}x)")
    elif pe < 0:
        score -= 16.0
        notes.append("Loss-Making (Negative P/E)")

    if 0 < fwd_pe < pe * 0.90:
        score += 10.0
        notes.append(f"Forward Earnings Expansion ({pe:.1f}x -> {fwd_pe:.1f}x)")

    if pe > 0 and rev_growth > 0.05:
        peg = pe / (rev_growth * 100.0)
        if peg <= 1.25:
            score += 10.0
            notes.append(f"Favorable PEG ({peg:.2f})")
        elif peg > 3.0:
            score -= 6.0

    if rs_20d >= 0.03:
        score += 8.0
        notes.append(f"Positive Factor Alpha (+{rs_20d * 100:.1f}% vs Nifty)")
    elif rs_20d <= -0.05:
        score -= 8.0

    score = round(max(0.0, min(100.0, score)), 1)
    if score >= 75 and (0 < pe <= 32 or (0 < fwd_pe <= 28)):
        style_tag = "UNDERVALUED_GARP"
    elif score >= 60:
        style_tag = "FAIR_GROWTH"
    elif pe > 60:
        style_tag = "EXPENSIVE_MOMENTUM"
    else:
        style_tag = "VALUE_TRAP_RISK"

    return {
        "analyst": "CFA_Valuation",
        "verdict": "BUY" if score >= 68.0 else ("HOLD" if score >= 45.0 else "AVOID"),
        "style_tag": style_tag,
        "score": score,
        "earnings_yield_pct": round(earnings_yield, 2),
        "equity_risk_premium_pct": round(erp, 2),
        "notes": notes[:3],
    }


def evaluate_risk_analyst(
    candles: List[dict],
    current_price: float,
    hygiene_metrics: Dict[str, Any],
    cap_segment: str,
) -> Dict[str, Any]:
    """Quantitative Tail Risk (Historical VaR-95, CVaR, COVID/Inflation -3σ Stress & Liquidity)."""
    closes = np.array([_sf(c.get("close")) for c in (candles or [])[-90:] if _sf(c.get("close")) > 0], dtype=np.float64)
    atr_pct_raw = _sf(hygiene_metrics.get("atr_pct"), 0.025) * 100.0
    if len(closes) >= 15:
        rets = np.diff(closes) / closes[:-1]
        raw_p5 = float(np.percentile(rets, 5)) * 100.0
        # Enforce realistic downside floor (monotonic synthetic rallies cannot report positive downside VaR)
        var_95 = min(-max(0.8, atr_pct_raw * 0.75), raw_p5)
        tail = rets[rets <= np.percentile(rets, 5)]
        raw_es = float(np.mean(tail)) * 100.0 if len(tail) > 0 else raw_p5 * 1.3
        cvar_95 = min(var_95 * 1.15, raw_es)
        daily_sigma = max(atr_pct_raw * 0.65, float(np.std(rets)) * 100.0)
    else:
        var_95 = -3.2
        cvar_95 = -4.8
        daily_sigma = 2.0

    # Estimated 10-day severe shock drawdown under Corona/Inflation tail regime
    stress_10d_loss_pct = round(max(-45.0, min(-4.0, -abs(daily_sigma) * math.sqrt(10.0) * 2.2)), 1)
    atr_pct = _sf(hygiene_metrics.get("atr_pct"), 0.025) * 100.0
    med_to = _sf(hygiene_metrics.get("median_turnover_cr"), 5.0)

    max_alloc_map = {"LARGE_CAP": 12.0, "MID_CAP": 9.0, "SMALL_CAP": 6.0, "MICRO_CAP": 4.0}
    max_cap = max_alloc_map.get(cap_segment, 6.0)
    if abs(cvar_95) >= 6.0 or atr_pct >= 5.0:
        max_cap = min(max_cap, 4.0)

    risk_score = 78.0 - max(0.0, abs(cvar_95) - 2.5) * 8.0 - (12.0 if med_to < 1.5 else 0.0)
    risk_score = round(max(10.0, min(98.0, risk_score)), 1)
    risk_tier = "LOW" if risk_score >= 72 else ("MODERATE" if risk_score >= 50 else "HIGH_TAIL_RISK")

    return {
        "analyst": "Risk_Analyst",
        "risk_tier": risk_tier,
        "score": risk_score,
        "var_95_daily_pct": round(var_95, 2),
        "cvar_95_expected_shortfall_pct": round(cvar_95, 2),
        "covid_inflation_stress_shock_pct": stress_10d_loss_pct,
        "recommended_max_capital_pct": round(max_cap, 1),
        "median_turnover_cr": round(med_to, 2),
    }


def evaluate_security_analyst(
    hygiene_tradable: bool,
    hygiene_veto: Optional[str],
    hygiene_metrics: Dict[str, Any],
    delivery_pct: Optional[float],
    corp_meta: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Security & Market Integrity Analyst (Manipulation, Circuit Locks, Event Blackouts)."""
    circuit_days = int(_sf(hygiene_metrics.get("circuit_days")))
    zero_vol_days = int(_sf(hygiene_metrics.get("zero_vol_days")))
    mad_ratio = _sf(hygiene_metrics.get("mad_ratio"), 1.0)
    alerts: List[str] = []
    score = 88.0

    if not hygiene_tradable and hygiene_veto:
        score -= 40.0
        alerts.append(hygiene_veto)
    if circuit_days >= 2:
        score -= 15.0
        alerts.append(f"Operator circuit sessions detected ({circuit_days}/20d)")
    if zero_vol_days >= 2:
        score -= 12.0
        alerts.append(f"Illiquid zero-volume sessions ({zero_vol_days}/20d)")
    if delivery_pct is not None and delivery_pct < 20.0:
        score -= 12.0
        alerts.append(f"Speculative low delivery ({delivery_pct:.0f}% < 20%)")
    if mad_ratio > 3.0:
        score -= 10.0
        alerts.append(f"Erratic price-spike ratio ({mad_ratio:.1f}x)")
    if corp_meta and corp_meta.get("risk_note"):
        score -= 8.0
        alerts.append(str(corp_meta["risk_note"]))

    score = round(max(0.0, min(100.0, score)), 1)
    verdict = "CLEAR" if score >= 70.0 and hygiene_tradable else ("WATCH" if score >= 45.0 else "BLOCKED")
    return {
        "analyst": "Security_Analyst",
        "verdict": verdict,
        "score": score,
        "integrity_alerts": alerts[:3],
    }


class AdvisoryPanel:
    """Unified entry point aggregating all 4 domain professionals deterministically."""

    @staticmethod
    def evaluate(
        *,
        info: Optional[Dict[str, Any]],
        candles: List[dict],
        current_price: float,
        indicators: Dict[str, Any],
        hygiene_tradable: bool,
        hygiene_veto: Optional[str],
        hygiene_metrics: Dict[str, Any],
        cap_segment: str,
        macro_regime: str = "NORMAL",
        delivery_pct: Optional[float] = None,
        corp_meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        clean_info = info if isinstance(info, dict) else {}
        ca = evaluate_ca_forensic(clean_info)
        cfa = evaluate_cfa_valuation(clean_info, indicators or {}, macro_regime)
        risk = evaluate_risk_analyst(candles, current_price, hygiene_metrics or {}, cap_segment)
        sec = evaluate_security_analyst(hygiene_tradable, hygiene_veto, hygiene_metrics or {}, delivery_pct, corp_meta)

        composite = round(
            (ca["score"] * 0.25)
            + (cfa["score"] * 0.25)
            + (risk["score"] * 0.25)
            + (sec["score"] * 0.25),
            1,
        )
        hard_block = (sec["verdict"] == "BLOCKED") or (ca["verdict"] == "FAIL")
        consensus = "DO_NOT_ENTER" if hard_block else ("APPROVED" if composite >= 65.0 else "CAUTION")

        return {
            "consensus": consensus,
            "composite_score": composite,
            "ca_forensic": ca,
            "cfa_valuation": cfa,
            "risk_analyst": risk,
            "security_analyst": sec,
        }
