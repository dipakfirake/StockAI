"""
Queue B Real-Profit Optimization & Win/Loss Attribution Service.

Optimizes ATR Stop-Loss width (preventing whipsaws), Coupled Ratchet T1 triggers,
and minimum Net Expected Value (EV%) floors using out-of-sample simulations and live
11-Day Swing Audit outcomes net of realistic 0.20% round-trip NSE charges.
"""

from __future__ import annotations

import json
import os
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional

import numpy as np

from backend.core.logging_config import get_logger
from backend.services.ml.ml_evaluator import simulate_coupled_ratchet_portfolio

logger = get_logger(__name__)

MODEL_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "models"))
QUEUE_B_PARAMS_PATH = os.path.join(MODEL_DIR, "queue_b_params.json")

DEFAULT_QUEUE_B_PARAMS: Dict[str, Any] = {
    "sl_atr_mult": 1.5,
    "sl_atr_mult_largecap": 1.25,
    "t1_ratchet_fraction": 0.55,
    "min_ev_pct_buy": 2.5,
    "min_calibrated_win_prob": 0.54,
    "round_trip_cost_pct": 0.20,
    "sector_multipliers": {},
    "validation_metrics": {},
}

_cached_params: Optional[Dict[str, Any]] = None
_cached_mtime: Optional[float] = None


def _current_queue_b_mtime() -> Optional[float]:
    try:
        return os.path.getmtime(QUEUE_B_PARAMS_PATH) if os.path.exists(QUEUE_B_PARAMS_PATH) else None
    except OSError:
        return None


def save_queue_b_params(params: Dict[str, Any]) -> Dict[str, Any]:
    """Atomically persist Queue B parameters to disk and refresh in-process cache."""
    global _cached_params, _cached_mtime
    merged = dict(DEFAULT_QUEUE_B_PARAMS)
    if isinstance(params, dict):
        merged.update(params)
    os.makedirs(os.path.dirname(QUEUE_B_PARAMS_PATH), exist_ok=True)
    tmp_path = f"{QUEUE_B_PARAMS_PATH}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(merged, f, indent=2)
    os.replace(tmp_path, QUEUE_B_PARAMS_PATH)
    _cached_params = merged
    _cached_mtime = _current_queue_b_mtime()
    return _cached_params


def load_queue_b_params(force_reload: bool = False) -> Dict[str, Any]:
    """Load tuned Queue B strategy parameters with mtime-aware cross-process hot-reload."""
    global _cached_params, _cached_mtime
    disk_mtime = _current_queue_b_mtime()
    if (
        not force_reload
        and _cached_params is not None
        and disk_mtime == _cached_mtime
    ):
        return _cached_params

    params = dict(DEFAULT_QUEUE_B_PARAMS)
    if os.path.exists(QUEUE_B_PARAMS_PATH):
        try:
            with open(QUEUE_B_PARAMS_PATH, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                params.update(loaded)
        except Exception as e:
            logger.warning("Failed to load Queue B params from %s: %s", QUEUE_B_PARAMS_PATH, e)

    _cached_params = params
    _cached_mtime = disk_mtime
    return params


def optimize_queue_b_parameters(
    buy_probabilities: np.ndarray,
    t2_probabilities: np.ndarray,
    highs_windows: List[np.ndarray],
    lows_windows: List[np.ndarray],
    closes_windows: List[np.ndarray],
    entry_prices: np.ndarray,
    atr_pcts: np.ndarray,
    save: bool = True,
) -> Dict[str, Any]:
    """
    Grid-search SL ATR multiplier, Coupled Ratchet T1 ratio, and probability threshold
    on chronological validation data to maximize Profit Factor * sqrt(Trades).
    """
    best_score = -1.0
    best_cfg: Dict[str, Any] = dict(DEFAULT_QUEUE_B_PARAMS)

    for sl_mult in (1.35, 1.50, 1.75):
        for t1_frac in (0.50, 0.55, 0.62):
            for prob_th in (0.50, 0.53, 0.56, 0.60):
                sim = simulate_coupled_ratchet_portfolio(
                    buy_probabilities,
                    t2_probabilities,
                    highs_windows,
                    lows_windows,
                    closes_windows,
                    entry_prices,
                    atr_pcts,
                    prob_threshold=prob_th,
                    sl_atr_mult=sl_mult,
                    t1_fraction=t1_frac,
                )
                trades = sim["trades"]
                if trades < 25:
                    continue
                pf = sim["profit_factor"]
                exp_val = sim["expectancy_pct"]
                score = (pf - 1.0) * np.sqrt(trades) + max(0.0, exp_val) * 2.0
                if score > best_score and exp_val > 0.2:
                    best_score = score
                    best_cfg = {
                        **DEFAULT_QUEUE_B_PARAMS,
                        "sl_atr_mult": sl_mult,
                        "sl_atr_mult_largecap": round(max(1.15, sl_mult - 0.2), 2),
                        "t1_ratchet_fraction": t1_frac,
                        "min_calibrated_win_prob": prob_th,
                        "validation_metrics": sim,
                    }

    if save:
        return save_queue_b_params(best_cfg)

    return best_cfg


def compute_live_audit_attribution(audits: Iterable[Any]) -> Dict[str, Any]:
    """
    Queue B Live Trade Attribution: summarizes win rate, stop-loss whipsaws,
    coupled ratchet locks, and sector expectancy across SwingTradeAudit records.
    """
    by_sector: Dict[str, List[float]] = defaultdict(list)
    by_sector_wins: Dict[str, int] = defaultdict(int)
    by_sector_sl: Dict[str, int] = defaultdict(int)

    total = 0
    for a in audits:
        sector = str(getattr(a, "sector", None) or "Unclassified")
        raw_ret = getattr(a, "profit_loss_pct", None)
        if raw_ret is None:
            raw_ret = getattr(a, "actual_return_pct", None)
        if raw_ret is None:
            raw_ret = getattr(a, "current_return_pct", None)
        ret = float(raw_ret or 0.0)
        status = str(getattr(a, "status", "") or "").upper()
        if "[CA_ADJ:" in str(getattr(a, "notes", "") or "") and status == "STOPLOSS_HIT" and ret <= -22.0:
            continue
        total += 1
        by_sector[sector].append(ret)
        if status in ("TARGET_ACHIEVED", "TARGET_1_ACHIEVED", "TARGET_2_ACHIEVED", "TARGET_3_ACHIEVED", "STOPPED_IN_PROFIT") or ret > 0:
            by_sector_wins[sector] += 1
        elif status == "STOPLOSS_HIT":
            by_sector_sl[sector] += 1

    sector_summary = {}
    sector_multipliers = {}
    for sec, rets in by_sector.items():
        n = len(rets)
        win_r = round(by_sector_wins[sec] / n * 100.0, 2) if n else 0.0
        avg_r = round(float(np.mean(rets)), 2) if n else 0.0
        sector_summary[sec] = {
            "count": n,
            "win_rate_pct": win_r,
            "avg_return_pct": avg_r,
            "sl_hits": by_sector_sl[sec],
        }
        # U-108: Bayesian shrinkage toward 1.0 once sample size >= 4, bounded [0.82, 1.12]
        if n >= 4:
            shrink = n / (n + 10.0)
            raw_mult = 1.0 + shrink * (avg_r / 20.0)
            sector_multipliers[sec] = round(float(np.clip(raw_mult, 0.82, 1.12)), 3)

    return {
        "total_evaluated": total,
        "sectors": sector_summary,
        "recommended_sector_multipliers": sector_multipliers,
    }


def compute_cooldown_symbols(audits: Iterable[Any], consecutive_losses: int = 2) -> Dict[str, Dict[str, Any]]:
    """
    U-109: Identify symbols with >= N consecutive stop-loss hits so Screener & AutoTrader
    can enforce stricter confirmation / temporary cooldowns.
    """
    by_sym: Dict[str, List[Any]] = defaultdict(list)
    for a in audits:
        sym = str(getattr(a, "symbol", "") or "").upper().strip()
        if sym:
            by_sym[sym].append(a)

    cooldowns: Dict[str, Dict[str, Any]] = {}
    for sym, rows in by_sym.items():
        rows_sorted = sorted(
            rows,
            key=lambda r: str(getattr(r, "updated_at", None) or getattr(r, "created_at", None) or ""),
            reverse=True,
        )
        streak = 0
        for r in rows_sorted:
            st = str(getattr(r, "status", "") or "").upper()
            ret = float(getattr(r, "profit_loss_pct", None) or getattr(r, "actual_return_pct", None) or 0.0)
            if st == "STOPLOSS_HIT" or (st == "CLOSED" and ret < -0.5):
                streak += 1
            elif st in ("TARGET_ACHIEVED", "TARGET_1_ACHIEVED", "TARGET_2_ACHIEVED", "TARGET_3_ACHIEVED", "STOPPED_IN_PROFIT") or ret > 0:
                break
        if streak >= max(2, int(consecutive_losses)):
            cooldowns[sym] = {"consecutive_losses": streak, "cooldown_active": True}
    return cooldowns
