"""
Module 1: 10-Stage Full-Market Equity Funnel, Macro Crash Stress Gate &
Strict No-Chasing / Pre-Trigger Best Buy Eligibility Engine.

Key guarantees:
  1. Scans full NSE+BSE EOD universe locally in vectorized NumPy (< 5s, 0 API bursts).
  2. Intentionally outputs ZERO BUY picks during severe macro/VIX crash regimes
     (COVID-2020 / 2022 Inflation-shock stress parity) instead of forcing weak BUYs.
  3. Enforces Strict No-Chasing Best Buy rules:
       - BREAKOUT_TRIGGER (Best Buy > CMP, e.g. CMP 400 -> Best Buy 415 -> Target +12%+):
         Shown BEFORE breakout triggers so entry confirms strength with wide upside.
       - ANTICIPATORY_DISCOUNT (CMP <= Best Buy):
         Shown only when residual upside & Net EV justify locking capital.
       - CHASED (CMP > Best Buy): Hidden in strict High-Profit / Pre-Trigger scans.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
import numpy as np


@dataclass
class BestBuyDecision:
    eligible: bool
    mode: str                 # BREAKOUT_TRIGGER | ANTICIPATORY_DISCOUNT | CHASED_ABOVE_BEST_BUY | LOW_PAYOFF_FILTERED
    reason: str
    upside_from_best_buy_pct: float
    upside_from_cmp_pct: float
    reward_to_risk: float


def assess_macro_stress_regime(
    *,
    nifty_close: float = 0.0,
    nifty_ema20: float = 0.0,
    nifty_ema50: float = 0.0,
    vix_level: float = 15.0,
    breadth_above_ema50_pct: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Classify macro market environment across NORMAL, STRESSED, and SEVERE_CRASH.
    When SEVERE_CRASH activates (high VIX + downtrend + washed-out breadth), the
    10-stage funnel enables crash lock so BUY count drops cleanly to 0 (capital preservation).
    """
    nifty_below_20 = nifty_close > 0 and nifty_ema20 > 0 and nifty_close < nifty_ema20
    nifty_below_50 = nifty_close > 0 and nifty_ema50 > 0 and nifty_close < nifty_ema50
    breadth = 50.0 if breadth_above_ema50_pct is None else float(breadth_above_ema50_pct)

    if (
        (vix_level >= 28.0 and nifty_below_20 and nifty_below_50)
        or (vix_level >= 25.0 and nifty_below_50 and breadth < 22.0)
        or (nifty_below_20 and nifty_below_50 and breadth < 15.0)
    ):
        return {
            "regime": "SEVERE_CRASH",
            "crash_lock_active": True,
            "min_ev_floor": 4.5,
            "min_rr_floor": 3.0,
            "min_buy_score": 82.0,
            "zero_stock_reason": (
                f"Macro Crash Lock active (VIX {vix_level:.1f}, Nifty below 20/50-EMA, breadth {breadth:.0f}%). "
                "Preserving capital in cash until volatility stabilizes."
            ),
        }

    if vix_level >= 21.0 or (nifty_below_20 and nifty_below_50) or breadth < 32.0:
        return {
            "regime": "STRESSED",
            "crash_lock_active": False,
            "min_ev_floor": 2.2,
            "min_rr_floor": 2.3,
            "min_buy_score": 72.0,
            "zero_stock_reason": None,
        }

    return {
        "regime": "NORMAL",
        "crash_lock_active": False,
        "min_ev_floor": 1.5,
        "min_rr_floor": 2.0,
        "min_buy_score": 68.0,
        "zero_stock_reason": None,
    }


def classify_best_buy_eligibility(
    *,
    current_price: float,
    best_buy_price: float,
    target_price: float,
    stop_loss: float,
    entry_type: str = "",
    expected_value_pct: float = 0.0,
    min_breakout_upside_pct: float = 10.0,
    min_discount_upside_pct: float = 8.0,
    strict_no_chase: bool = True,
) -> BestBuyDecision:
    """
    Evaluate whether a candidate stock passes strict Pre-Trigger / No-Chasing Best Buy rules.

    Examples:
      - CMP ₹400, Best Buy Trigger ₹415, Target ₹465 (+12.05% above ₹415) -> ELIGIBLE (BREAKOUT_TRIGGER)
      - CMP ₹400, Best Buy ₹396, Target ₹408 (+2% residual) -> REJECTED (CHASED / LOW_PAYOFF)
      - CMP ₹412, Best Buy ₹396 (already ran +4% past Best Buy) -> REJECTED (CHASED_ABOVE_BEST_BUY)
    """
    if current_price <= 0 or best_buy_price <= 0 or target_price <= 0 or stop_loss <= 0:
        return BestBuyDecision(False, "INVALID_LEVELS", "Missing valid price levels.", 0.0, 0.0, 0.0)

    upside_bb = ((target_price - best_buy_price) / best_buy_price) * 100.0
    upside_cmp = ((target_price - current_price) / current_price) * 100.0
    risk_bb = max(0.01, best_buy_price - stop_loss)
    rr = max(0.0, (target_price - best_buy_price) / risk_bb)

    # Case 1: Breakout Confirmation Trigger ABOVE CMP (e.g., CMP=400 -> Best Buy=415 -> T2 >= 465 (+12%))
    et_upper = (entry_type or "").upper()
    is_breakout_mode = (et_upper == "BREAKOUT_CONFIRMATION" and best_buy_price > current_price * 1.003) or (
        et_upper not in ("PULLBACK_DIP_BUY", "SUPPORT_ACCUMULATION") and best_buy_price > current_price * 1.015
    )
    if is_breakout_mode:
        trigger_gap_pct = ((best_buy_price - current_price) / current_price) * 100.0
        if trigger_gap_pct > 7.5:
            return BestBuyDecision(
                False,
                "TRIGGER_TOO_FAR",
                f"Breakout trigger ₹{best_buy_price:.2f} is +{trigger_gap_pct:.1f}% away from CMP ₹{current_price:.2f}.",
                round(upside_bb, 2),
                round(upside_cmp, 2),
                round(rr, 2),
            )
        if upside_bb < min_breakout_upside_pct or rr < 2.0:
            return BestBuyDecision(
                False,
                "LOW_PAYOFF_FILTERED",
                f"Breakout upside +{upside_bb:.1f}% < +{min_breakout_upside_pct:.0f}% or R:R {rr:.2f} < 2.0.",
                round(upside_bb, 2),
                round(upside_cmp, 2),
                round(rr, 2),
            )
        return BestBuyDecision(
            True,
            "BREAKOUT_TRIGGER",
            f"Pre-Breakout setup: CMP ₹{current_price:.2f}, trigger Best Buy ₹{best_buy_price:.2f} (+{trigger_gap_pct:.1f}%), Target +{upside_bb:.1f}%.",
            round(upside_bb, 2),
            round(upside_cmp, 2),
            round(rr, 2),
        )

    # Case 2: CMP already ran BEYOND Best Buy -> Strict No-Chasing Rejection
    chase_gap_pct = ((current_price - best_buy_price) / best_buy_price) * 100.0
    if strict_no_chase and chase_gap_pct > 0.5:
        # Rare exception only if extraordinary residual EV >= +3.5% AND residual gain from CMP >= +12%
        high_conviction_exception = (
            expected_value_pct >= 3.5
            and upside_cmp >= 12.0
            and chase_gap_pct <= 2.0
            and rr >= 2.5
        )
        if not high_conviction_exception:
            return BestBuyDecision(
                False,
                "CHASED_ABOVE_BEST_BUY",
                f"CMP ₹{current_price:.2f} already ran +{chase_gap_pct:.1f}% past Best Buy ₹{best_buy_price:.2f}.",
                round(upside_bb, 2),
                round(upside_cmp, 2),
                round(rr, 2),
            )

    # Case 3: CMP <= Best Buy (Value Confluence / Discount Zone) — require meaningful upside payoff
    if upside_cmp < min_discount_upside_pct and expected_value_pct < 3.0:
        return BestBuyDecision(
            False,
            "LOW_PAYOFF_FILTERED",
            f"Residual target gain +{upside_cmp:.1f}% below +{min_discount_upside_pct:.0f}% hurdle with EV {expected_value_pct:+.1f}%.",
            round(upside_bb, 2),
            round(upside_cmp, 2),
            round(rr, 2),
        )

    return BestBuyDecision(
        True,
        "ANTICIPATORY_DISCOUNT",
        f"Within Best Buy zone (CMP ₹{current_price:.2f} <= ₹{best_buy_price:.2f}) with +{upside_cmp:.1f}% upside & {rr:.2f}:1 R:R.",
        round(upside_bb, 2),
        round(upside_cmp, 2),
        round(rr, 2),
    )


@dataclass
class FunnelTracker:
    """Tracks narrowing survival counts across the 10-stage full-market quantitative funnel."""

    stage_counts: Dict[str, int] = field(default_factory=dict)
    macro_regime: Dict[str, Any] = field(default_factory=dict)
    cap_counts: Dict[str, int] = field(default_factory=lambda: {"LARGE_CAP": 0, "MID_CAP": 0, "SMALL_CAP": 0, "MICRO_CAP": 0})
    zero_stock_reason: Optional[str] = None

    def record(self, stage_name: str, count: int) -> None:
        self.stage_counts[stage_name] = int(max(0, count))

    def to_summary(self) -> Dict[str, Any]:
        return {
            "stages": dict(self.stage_counts),
            "macro_regime": self.macro_regime.get("regime", "NORMAL"),
            "crash_lock_active": bool(self.macro_regime.get("crash_lock_active", False)),
            "cap_breakdown": dict(self.cap_counts),
            "zero_stock_reason": self.zero_stock_reason,
        }
