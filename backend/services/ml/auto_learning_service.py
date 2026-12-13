"""
Closed-Loop Self-Learning & Auto-Recovery Engine (Module 11).

Implements bounded, rules-compliant, offline-first autonomous model governance:
  1. Bayesian Queue B Attribution & Cooldown Auto-Tuner (post-market, 0 external APIs)
  2. Live Degradation & PSI Drift Auto-Recovery Guardrail (DEFENSIVE_RECOVERY + Vault auto-rollback)
  3. Weekend Gated Walk-Forward Ensemble Retrainer (Blind OOS Gatekeeper + Vault backup/restore)
  4. Admin Pause/Resume & 1-Click Rollback controls

All execution reads strictly from local PostgreSQL & disk artifacts, uses bounded
parameter clamps, enforces OMP/MKL single-threading on low-core VMs, and uses
single-flight locks to prevent overlapping runs.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

import numpy as np
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.core.logging_config import get_logger
from backend.services.ml.model_registry import model_registry
from backend.services.ml.queue_b_optimizer import (
    DEFAULT_QUEUE_B_PARAMS,
    compute_cooldown_symbols,
    compute_live_audit_attribution,
    load_queue_b_params,
    save_queue_b_params,
)

logger = get_logger(__name__)

MODEL_DIR = Path(__file__).resolve().parents[2] / "models"
AUTO_LEARNING_STATE_PATH = MODEL_DIR / "auto_learning_state.json"
OOS_REPORT_PATH = MODEL_DIR / "ensemble_oos_report.json"

_INPROC_RETRAIN_LOCK = threading.Lock()
_DEFAULT_STATE: Dict[str, Any] = {
    "enabled": True,
    "recovery_mode": "NORMAL",
    "recovery_reason": None,
    "position_risk_scale": 1.0,
    "cooldown_symbols": [],
    "last_autotune_utc": None,
    "last_recovery_check_utc": None,
    "last_retrain_utc": None,
    "last_retrain_verdict": None,
    "last_auto_promoted_tag": None,
    "last_auto_promoted_utc": None,
    "previous_vault_tag": None,
    "last_rollback_utc": None,
    "rolling_metrics": {},
    "history": [],
}


def load_auto_learning_state(state_path: Optional[Path] = None) -> Dict[str, Any]:
    """Load persisted auto-learning state safely."""
    path = Path(state_path) if state_path else AUTO_LEARNING_STATE_PATH
    state = {**_DEFAULT_STATE, "cooldown_symbols": [], "rolling_metrics": {}, "history": []}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                state.update(loaded)
        except Exception as exc:
            logger.warning("Failed reading auto_learning_state.json: %s", exc)
    return state


def save_auto_learning_state(state: Dict[str, Any], state_path: Optional[Path] = None) -> Dict[str, Any]:
    """Atomically persist auto-learning state to disk."""
    path = Path(state_path) if state_path else AUTO_LEARNING_STATE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    clean = {**_DEFAULT_STATE, **(state or {})}
    clean["history"] = list(clean.get("history") or [])[-25:]
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(clean, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return clean


def _append_history(state: Dict[str, Any], event_type: str, summary: str, details: Optional[Dict[str, Any]] = None) -> None:
    hist = list(state.get("history") or [])
    hist.append({
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "event": event_type,
        "summary": summary,
        "details": details or {},
    })
    state["history"] = hist[-25:]


def set_auto_learning_enabled(enabled: bool, actor: str = "admin", state_path: Optional[Path] = None) -> Dict[str, Any]:
    """Admin kill-switch to enable or pause autonomous learning & recovery."""
    state = load_auto_learning_state(state_path)
    state["enabled"] = bool(enabled)
    _append_history(
        state,
        "ADMIN_TOGGLE",
        f"Auto-learning {'ENABLED' if enabled else 'PAUSED'} by {actor}",
        {"enabled": bool(enabled), "actor": actor},
    )
    return save_auto_learning_state(state, state_path)


def _extract_matured_audits(audits: Iterable[Any]) -> List[Any]:
    from backend.services.swing_audit_service import is_matured_audit

    out = []
    for a in audits:
        if not is_matured_audit(a):
            continue
        st = str(getattr(a, "status", "") or "").upper()
        ret = float(getattr(a, "profit_loss_pct", 0.0) or 0.0)
        if "[CA_ADJ:" in str(getattr(a, "notes", "") or "") and st == "STOPLOSS_HIT" and ret <= -22.0:
            continue
        out.append(a)
    return out


async def _fetch_matured_audits(db: AsyncSession, limit: Optional[int] = None) -> List[Any]:
    from backend.models.swing_audit import SwingTradeAudit

    stmt = select(SwingTradeAudit).order_by(
        SwingTradeAudit.exit_date.desc().nullslast(),
        SwingTradeAudit.updated_at.desc().nullslast(),
    )
    rows = list((await db.execute(stmt)).scalars().all())
    matured = _extract_matured_audits(rows)
    if limit is not None and limit > 0:
        return matured[:limit]
    return matured


def compute_rolling_audit_metrics(audits: Iterable[Any]) -> Dict[str, float]:
    """Compute realized Win Rate %, Profit Factor, and Avg Return % on matured audits."""
    rows = _extract_matured_audits(audits)
    if not rows:
        return {"count": 0, "win_rate_pct": 0.0, "profit_factor": 0.0, "avg_return_pct": 0.0, "sl_rate_pct": 0.0}

    wins = 0
    sl_hits = 0
    gross_win = 0.0
    gross_loss = 0.0
    rets: List[float] = []
    for a in rows:
        st = str(getattr(a, "status", "") or "").upper()
        ret = float(getattr(a, "profit_loss_pct", 0.0) or 0.0)
        pnl_rs = float(getattr(a, "realized_pnl_rupees", 0.0) or 0.0)
        if pnl_rs == 0.0 and ret != 0.0:
            cap = float(getattr(a, "allocated_capital", 100000.0) or 100000.0)
            pnl_rs = (ret / 100.0) * cap
        rets.append(ret)
        if st in ("TARGET_ACHIEVED", "TARGET_1_ACHIEVED", "TARGET_2_ACHIEVED", "TARGET_3_ACHIEVED", "STOPPED_IN_PROFIT") or (
            st == "DAY_11_EXIT" and ret > 0
        ):
            wins += 1
        if st == "STOPLOSS_HIT":
            sl_hits += 1
        if pnl_rs > 0:
            gross_win += pnl_rs
        elif pnl_rs < 0:
            gross_loss += abs(pnl_rs)

    n = len(rows)
    pf = round(gross_win / gross_loss, 3) if gross_loss > 0 else (9.99 if gross_win > 0 else 0.0)
    return {
        "count": n,
        "win_rate_pct": round((wins / n) * 100.0, 2),
        "profit_factor": pf,
        "avg_return_pct": round(float(np.mean(rets)), 2),
        "sl_rate_pct": round((sl_hits / n) * 100.0, 2),
    }


async def run_bayesian_queue_b_autotune(
    db: AsyncSession,
    min_matured_samples: int = 15,
    state_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Tune Queue B Bayesian sector multipliers, symbol cooldowns, and ATR stop multiplier
    from matured local SwingTradeAudit history (0 external API calls).
    """
    state = load_auto_learning_state(state_path)
    if not state.get("enabled", True):
        return {"status": "paused_by_admin"}

    matured = await _fetch_matured_audits(db)
    if len(matured) < int(min_matured_samples):
        return {
            "status": "insufficient_samples",
            "matured_count": len(matured),
            "required": int(min_matured_samples),
        }

    attrib = compute_live_audit_attribution(matured)
    cooldowns = compute_cooldown_symbols(matured, consecutive_losses=2)
    cooldown_list = sorted(sym for sym, info in cooldowns.items() if info.get("cooldown_active"))
    rolling = compute_rolling_audit_metrics(matured[:40])

    qb = dict(load_queue_b_params(force_reload=True))
    existing_sectors = dict(qb.get("sector_multipliers") or {})
    existing_sectors.update(attrib.get("recommended_sector_multipliers") or {})
    qb["sector_multipliers"] = existing_sectors
    qb["cooldown_symbols"] = cooldown_list

    # Gently tune sl_atr_mult based on empirical SL whipsaw rate, strictly bounded [1.35, 1.80]
    cur_sl = float(qb.get("sl_atr_mult", DEFAULT_QUEUE_B_PARAMS["sl_atr_mult"]))
    sl_rate = float(rolling.get("sl_rate_pct", 25.0))
    if sl_rate > 35.0:
        cur_sl = min(1.80, cur_sl + 0.05)
    elif sl_rate < 18.0 and rolling.get("profit_factor", 1.0) >= 1.2:
        cur_sl = max(1.35, cur_sl - 0.05)
    qb["sl_atr_mult"] = round(cur_sl, 2)
    qb["sl_atr_mult_largecap"] = round(max(1.15, cur_sl - 0.20), 2)
    save_queue_b_params(qb)

    now_iso = datetime.now(timezone.utc).isoformat()
    state["last_autotune_utc"] = now_iso
    state["cooldown_symbols"] = cooldown_list
    _append_history(
        state,
        "BAYESIAN_AUTOTUNE",
        f"Updated {len(existing_sectors)} sector multipliers, {len(cooldown_list)} cooldowns, sl_atr={qb['sl_atr_mult']}",
        {"matured_count": len(matured), "rolling": rolling, "sl_atr_mult": qb["sl_atr_mult"]},
    )
    save_auto_learning_state(state, state_path)

    return {
        "status": "updated",
        "matured_count": len(matured),
        "sector_multipliers": existing_sectors,
        "cooldown_symbols": cooldown_list,
        "sl_atr_mult": qb["sl_atr_mult"],
        "rolling": rolling,
    }


def _should_auto_rollback_recent_promotion(state: Dict[str, Any], registry: Any) -> Optional[str]:
    prev_tag = state.get("previous_vault_tag")
    promoted_utc = state.get("last_auto_promoted_utc")
    if not prev_tag or not promoted_utc or not state.get("last_auto_promoted_tag"):
        return None
    try:
        dt = datetime.fromisoformat(str(promoted_utc).replace("Z", "+00:00"))
        if datetime.now(timezone.utc) - dt > timedelta(days=14):
            return None
        available = {b.get("tag") for b in registry.list_backups(verify_hashes=False)}
        return str(prev_tag) if prev_tag in available else None
    except Exception:
        return None


async def evaluate_live_health_and_autorecover(
    db: AsyncSession,
    window: int = 25,
    min_samples: int = 20,
    current_psi: Optional[float] = None,
    state_path: Optional[Path] = None,
    registry: Any = None,
) -> Dict[str, Any]:
    """
    Evaluate rolling matured trade outcomes + PSI drift and trigger DEFENSIVE_RECOVERY
    (and Vault auto-rollback if a recent auto-promotion degraded live accuracy).
    """
    reg = registry or model_registry
    state = load_auto_learning_state(state_path)
    if not state.get("enabled", True):
        return {"status": "paused_by_admin", "recovery_mode": state.get("recovery_mode", "NORMAL")}

    recent = await _fetch_matured_audits(db, limit=window)
    rolling = compute_rolling_audit_metrics(recent)
    if current_psi is not None:
        rolling["feature_psi"] = round(float(current_psi), 4)

    now_iso = datetime.now(timezone.utc).isoformat()
    state["last_recovery_check_utc"] = now_iso
    state["rolling_metrics"] = rolling

    n = int(rolling["count"])
    wr = float(rolling["win_rate_pct"])
    pf = float(rolling["profit_factor"])
    psi_bad = current_psi is not None and float(current_psi) > 0.25
    perf_bad = n >= int(min_samples) and (wr < 45.0 or pf < 0.85)
    degraded = perf_bad or psi_bad

    qb = dict(load_queue_b_params(force_reload=True))
    rollback_executed: Optional[str] = None
    action_taken = "NO_CHANGE"

    if degraded:
        reasons = []
        if n >= int(min_samples) and wr < 45.0:
            reasons.append(f"rolling_win_rate={wr:.1f}%<45%")
        if n >= int(min_samples) and pf < 0.85:
            reasons.append(f"rolling_pf={pf:.2f}<0.85")
        if psi_bad:
            reasons.append(f"psi={float(current_psi):.3f}>0.25")
        reason_str = ", ".join(reasons)

        state["recovery_mode"] = "DEFENSIVE_RECOVERY"
        state["recovery_reason"] = reason_str
        state["position_risk_scale"] = 0.65
        qb["min_calibrated_win_prob"] = round(max(float(qb.get("min_calibrated_win_prob", 0.54)), 0.58), 3)
        qb["min_ev_pct_buy"] = round(max(float(qb.get("min_ev_pct_buy", 1.5)), 2.2), 2)
        qb["recovery_mode"] = "DEFENSIVE_RECOVERY"
        save_queue_b_params(qb)

        rollback_tag = _should_auto_rollback_recent_promotion(state, reg)
        if rollback_tag:
            try:
                reg.rollback_to_backup(rollback_tag, hot_reload=True, actor="auto_recovery")
                rollback_executed = rollback_tag
                state["last_auto_promoted_tag"] = None
                state["last_auto_promoted_utc"] = None
                state["previous_vault_tag"] = None
                state["last_rollback_utc"] = now_iso
                action_taken = "DEFENSIVE_AND_VAULT_ROLLBACK"
            except Exception as exc:
                logger.warning("Auto-recovery Vault rollback failed (%s): %s", rollback_tag, exc)
                action_taken = "DEFENSIVE_RECOVERY"
        else:
            action_taken = "DEFENSIVE_RECOVERY"

        _append_history(state, "AUTO_RECOVERY_TRIGGERED", reason_str, {"action": action_taken, "rollback_tag": rollback_executed})
    elif state.get("recovery_mode") == "DEFENSIVE_RECOVERY":
        recovered = (n >= int(min_samples) and wr >= 52.0 and pf >= 1.10) and (current_psi is None or float(current_psi) <= 0.20)
        if recovered:
            state["recovery_mode"] = "NORMAL"
            state["recovery_reason"] = None
            state["position_risk_scale"] = 1.0
            qb["min_calibrated_win_prob"] = DEFAULT_QUEUE_B_PARAMS["min_calibrated_win_prob"]
            qb["min_ev_pct_buy"] = DEFAULT_QUEUE_B_PARAMS["min_ev_pct_buy"]
            qb["recovery_mode"] = "NORMAL"
            save_queue_b_params(qb)
            action_taken = "RECOVERED_TO_NORMAL"
            _append_history(state, "RECOVERY_CLEARED", f"Metrics recovered (WR={wr:.1f}%, PF={pf:.2f})", rolling)

    save_auto_learning_state(state, state_path)
    return {
        "status": "checked",
        "recovery_mode": state["recovery_mode"],
        "action": action_taken,
        "rollback_tag": rollback_executed,
        "rolling_metrics": rolling,
    }


def _read_oos_summary(report_path: Optional[Path] = None) -> Dict[str, float]:
    fp = Path(report_path) if report_path else OOS_REPORT_PATH
    if not fp.exists():
        return {}
    try:
        data = json.loads(fp.read_text(encoding="utf-8"))
        cal = (data.get("oos_classification") or {}).get("ensemble_calibrated") or {}
        port = data.get("oos_portfolio_net_of_cost") or {}
        return {
            "auc_roc": float(cal.get("auc_roc", 0.0) or 0.0),
            "brier_score": float(cal.get("brier_score", 1.0) or 1.0),
            "profit_factor": float(port.get("profit_factor", 0.0) or 0.0),
            "max_drawdown_pct": float(port.get("max_drawdown_pct", 100.0) or 100.0),
        }
    except Exception:
        return {}


def passes_blind_oos_gatekeeper(
    candidate: Dict[str, float],
    baseline: Optional[Dict[str, float]] = None,
) -> tuple[bool, str]:
    """Compare candidate OOS metrics against production baseline with strict anti-regression gates."""
    c_auc = float(candidate.get("auc_roc", 0.0))
    c_brier = float(candidate.get("brier_score", 1.0))
    c_pf = float(candidate.get("profit_factor", 0.0))

    if baseline and baseline.get("auc_roc", 0.0) > 0:
        b_auc = float(baseline["auc_roc"])
        b_brier = float(baseline.get("brier_score", 1.0))
        b_pf = float(baseline.get("profit_factor", 0.0))
        if c_auc < max(0.54, b_auc - 0.005):
            return False, f"OOS AUC regressed ({c_auc:.4f} < baseline {b_auc:.4f})"
        if c_brier > b_brier + 0.002:
            return False, f"OOS Brier worsened ({c_brier:.4f} > baseline {b_brier:.4f})"
        if c_pf < max(1.05, b_pf - 0.02):
            return False, f"OOS Profit Factor regressed ({c_pf:.3f} < baseline {b_pf:.3f})"
        return True, f"Passed OOS Gatekeeper (AUC {b_auc:.3f}->{c_auc:.3f}, PF {b_pf:.2f}->{c_pf:.2f})"

    if c_auc >= 0.55 and c_pf >= 1.05:
        return True, f"Passed cold-start OOS Gatekeeper (AUC={c_auc:.3f}, PF={c_pf:.2f})"
    return False, f"Failed cold-start OOS Gatekeeper (AUC={c_auc:.3f}, PF={c_pf:.2f})"


def run_gated_weekend_retrain(
    retrain_trees: bool = True,
    calibrate_only: bool = False,
    retrain_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    state_path: Optional[Path] = None,
    report_path: Optional[Path] = None,
    registry: Any = None,
) -> Dict[str, Any]:
    """
    Run single-flight bounded retrain behind Vault backup + Blind OOS Gatekeeper.
    Automatically restores the Vault backup if candidate OOS regresses.
    """
    state = load_auto_learning_state(state_path)
    if not state.get("enabled", True):
        return {"status": "paused_by_admin", "promoted": False}

    if not _INPROC_RETRAIN_LOCK.acquire(blocking=False):
        return {"status": "skipped_lock_held", "promoted": False}

    reg = registry or model_registry
    now_dt = datetime.now(timezone.utc)
    backup_tag = f"pre_auto_{now_dt.strftime('%Y%m%d_%H%M%S')}"
    try:
        os.environ["OMP_NUM_THREADS"] = "1"
        os.environ["MKL_NUM_THREADS"] = "1"

        rpt_fp = Path(report_path) if report_path else OOS_REPORT_PATH
        prev_report_raw: Optional[str] = None
        if rpt_fp.exists():
            try:
                prev_report_raw = rpt_fp.read_text(encoding="utf-8")
            except Exception:
                prev_report_raw = None

        baseline = _read_oos_summary(rpt_fp)
        reg.create_backup(
            backup_tag,
            description="Pre-auto-retrain safety snapshot",
            overwrite=True,
            actor="auto_learning",
        )

        if retrain_fn is None:
            from backend.scripts.retrain_institutional_ensemble import run_pipeline
            retrain_fn = run_pipeline

        report = retrain_fn(
            force_download=False,
            calibrate_only=calibrate_only,
            retrain_trees=retrain_trees,
        ) or {}

        cal = (report.get("oos_classification") or {}).get("ensemble_calibrated") or {}
        port = report.get("oos_portfolio_net_of_cost") or {}
        candidate = {
            "auc_roc": float(cal.get("auc_roc", 0.0) or 0.0),
            "brier_score": float(cal.get("brier_score", 1.0) or 1.0),
            "profit_factor": float(port.get("profit_factor", 0.0) or 0.0),
            "max_drawdown_pct": float(port.get("max_drawdown_pct", 100.0) or 100.0),
        }

        ok, verdict_msg = passes_blind_oos_gatekeeper(candidate, baseline=baseline)
        state["last_retrain_utc"] = now_dt.isoformat()
        state["last_retrain_verdict"] = verdict_msg

        if ok:
            promoted_tag = f"auto_promoted_{now_dt.strftime('%Y%m%d_%H%M%S')}"
            try:
                reg.create_backup(
                    promoted_tag,
                    description=f"Auto-promoted after passing OOS Gatekeeper: {verdict_msg}",
                    overwrite=True,
                    actor="auto_learning",
                )
            except Exception:
                promoted_tag = "auto_promoted_live"
            state["last_auto_promoted_tag"] = promoted_tag
            state["last_auto_promoted_utc"] = now_dt.isoformat()
            state["previous_vault_tag"] = backup_tag
            state["recovery_mode"] = "NORMAL"
            state["recovery_reason"] = None
            state["position_risk_scale"] = 1.0
            reg.hot_reload_all_models()
            _append_history(state, "AUTO_RETRAIN_PROMOTED", verdict_msg, {"candidate": candidate, "backup_tag": backup_tag})
            save_auto_learning_state(state, state_path)
            return {
                "status": "promoted",
                "promoted": True,
                "verdict": verdict_msg,
                "candidate": candidate,
                "baseline": baseline,
                "backup_tag": backup_tag,
            }

        # Gatekeeper failed -> restore pre-retrain vault cleanly + restore previous OOS report
        reg.rollback_to_backup(backup_tag, hot_reload=True, save_pre_rollback_snapshot=False, actor="auto_gatekeeper")
        if prev_report_raw is not None:
            try:
                rpt_fp.write_text(prev_report_raw, encoding="utf-8")
            except Exception:
                pass
        _append_history(state, "AUTO_RETRAIN_REJECTED", verdict_msg, {"candidate": candidate, "restored_tag": backup_tag})
        save_auto_learning_state(state, state_path)
        return {
            "status": "rejected_restored_vault",
            "promoted": False,
            "verdict": verdict_msg,
            "candidate": candidate,
            "baseline": baseline,
            "restored_tag": backup_tag,
        }
    finally:
        _INPROC_RETRAIN_LOCK.release()
