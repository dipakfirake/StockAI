"""
Out-of-Sample Quantitative Backtest & Model Evaluation Engine.

Simulates StockAI's exact coupled T1-to-breakeven ratchet, Stop-Loss first-touch
tie-break, 11-day time stop, and 0.20% round-trip NSE brokerage/STT/slippage cost
across blind out-of-sample predictions before allowing any model weights to promote.
"""

from __future__ import annotations

from typing import Dict, List, Optional

import numpy as np
from sklearn.metrics import brier_score_loss, roc_auc_score


def simulate_coupled_ratchet_portfolio(
    buy_probabilities: np.ndarray,
    t2_probabilities: np.ndarray,
    highs_windows: List[np.ndarray],
    lows_windows: List[np.ndarray],
    closes_windows: List[np.ndarray],
    entry_prices: np.ndarray,
    atr_pcts: np.ndarray,
    *,
    prob_threshold: float = 0.54,
    sl_atr_mult: float = 1.5,
    t1_fraction: float = 0.55,
    round_trip_cost: float = 0.0030,
    prebuy_fill_probabilities: Optional[np.ndarray] = None,
) -> Dict[str, float]:
    """
    Simulate realistic 11-day coupled-ratchet swing trades on blind OOS signals.
    Returns exact financial KPIs (win_rate, profit_factor, expectancy_pct, max_dd, trades).
    """
    trade_returns: List[float] = []
    wins = 0
    whipsaw_losses = 0

    for i in range(len(entry_prices)):
        p_win = float(buy_probabilities[i])
        p_t2 = float(t2_probabilities[i])
        if prebuy_fill_probabilities is not None and i < len(prebuy_fill_probabilities):
            p_eff = float(np.clip(float(prebuy_fill_probabilities[i]) * p_t2, 0.0, 1.0))
        else:
            p_eff = float(np.clip(0.65 * p_win + 0.35 * p_t2, 0.0, 1.0))
        if p_eff < prob_threshold:
            continue

        entry = float(entry_prices[i])
        a_pct = float(np.clip(atr_pcts[i], 0.015, 0.060))
        if entry <= 0.0:
            continue

        sl_pct = float(np.clip(sl_atr_mult * a_pct, 0.020, 0.085))
        t2_pct = float(np.clip(max(2.05 * sl_pct, 3.0 * a_pct), 0.045, 0.18))
        t1_pct = t1_fraction * t2_pct

        # Net Expectancy pre-filter using effective calibrated win probability
        ev_pct = (p_eff * t2_pct - (1.0 - p_eff) * sl_pct - round_trip_cost) * 100.0
        if ev_pct < 0.5:
            continue

        hi_arr = highs_windows[i]
        lo_arr = lows_windows[i]
        cl_arr = closes_windows[i]
        if len(cl_arr) == 0:
            continue

        sl_px = entry * (1.0 - sl_pct)
        t1_px = entry * (1.0 + t1_pct)
        t2_px = entry * (1.0 + t2_pct)
        be_px = entry * 1.004  # Locks +0.4% profit once T1 achieved

        ratchet_active = False
        net_ret = (float(cl_arr[-1]) / entry - 1.0) - round_trip_cost

        for d in range(min(11, len(cl_arr))):
            h_d = float(hi_arr[d])
            l_d = float(lo_arr[d])
            active_sl = be_px if ratchet_active else sl_px

            # Conservative SL check first on same bar before T1/T2
            if l_d <= active_sl:
                gross = (active_sl / entry) - 1.0
                net_ret = gross - round_trip_cost
                if not ratchet_active:
                    whipsaw_losses += 1
                else:
                    wins += 1
                break

            if not ratchet_active and h_d >= t1_px:
                ratchet_active = True

            if h_d >= t2_px:
                net_ret = t2_pct - round_trip_cost
                wins += 1
                break
        else:
            if net_ret > 0:
                wins += 1

        trade_returns.append(net_ret)

    n_trades = len(trade_returns)
    if n_trades == 0:
        return {
            "trades": 0,
            "win_rate_pct": 0.0,
            "profit_factor": 0.0,
            "expectancy_pct": 0.0,
            "total_return_pct": 0.0,
            "max_drawdown_pct": 0.0,
            "whipsaw_losses": 0,
        }

    arr = np.asarray(trade_returns, dtype=np.float64)
    gross_wins = float(np.sum(arr[arr > 0]))
    gross_losses = float(abs(np.sum(arr[arr < 0])))
    pf = (gross_wins / gross_losses) if gross_losses > 1e-8 else (3.0 if gross_wins > 0 else 0.0)

    # Realistic 10% fixed-fractional allocation per concurrent swing position
    equity = np.cumprod(1.0 + np.clip(0.10 * arr, -0.05, 0.08))
    peaks = np.maximum.accumulate(equity)
    drawdowns = (peaks - equity) / np.maximum(peaks, 1e-8) * 100.0
    dd = float(np.max(drawdowns))
    ulcer_index = float(np.sqrt(np.mean(drawdowns ** 2)))
    tot_ret = float((equity[-1] - 1.0) * 100.0)
    calmar = round(tot_ret / max(dd, 0.5), 3)
    neg_arr = arr[arr < 0]
    down_std = float(np.std(neg_arr)) if len(neg_arr) > 1 else 0.02
    sortino = round(float(np.mean(arr) / max(down_std, 1e-4) * np.sqrt(min(252, n_trades))), 3)

    return {
        "trades": int(n_trades),
        "win_rate_pct": round((wins / n_trades) * 100.0, 2),
        "profit_factor": round(float(pf), 3),
        "expectancy_pct": round(float(np.mean(arr) * 100.0), 3),
        "total_return_pct": round(tot_ret, 2),
        "max_drawdown_pct": round(dd, 2),
        "calmar_ratio": calmar,
        "sortino_ratio": sortino,
        "ulcer_index": round(ulcer_index, 3),
        "whipsaw_losses": int(whipsaw_losses),
    }


def evaluate_classification_and_calibration(y_true_binary: np.ndarray, probs: np.ndarray) -> Dict[str, float]:
    """Compute exact out-of-sample AUC-ROC and Brier calibration error."""
    y_b = np.asarray(y_true_binary, dtype=np.int64)
    p = np.clip(np.asarray(probs, dtype=np.float64), 0.001, 0.999)
    auc = 0.5
    if len(np.unique(y_b)) >= 2:
        try:
            auc = float(roc_auc_score(y_b, p))
        except Exception:
            auc = 0.5
    brier = float(brier_score_loss(y_b, p)) if len(y_b) > 0 else 0.25
    return {
        "auc_roc": round(auc, 4),
        "brier_score": round(brier, 4),
    }
