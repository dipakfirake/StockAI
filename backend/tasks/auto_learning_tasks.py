"""Celery tasks for Closed-Loop Bayesian Auto-Tuning, Live Health Recovery & Gated Weekend Retrain."""

from __future__ import annotations

from typing import Any, Dict

from backend.celery_app import celery_app
from backend.core.celery_async import run_in_worker_loop
from backend.core.logging_config import get_logger

logger = get_logger(__name__)


async def _run_daily_autotune_and_recovery_async() -> Dict[str, Any]:
    from backend.core.database import AsyncSessionLocal
    from backend.services.admin_alerts_service import record_admin_alert_async
    from backend.services.ml.auto_learning_service import (
        evaluate_live_health_and_autorecover,
        run_bayesian_queue_b_autotune,
    )

    async with AsyncSessionLocal() as db:
        tune_res = await run_bayesian_queue_b_autotune(db)
        rec_res = await evaluate_live_health_and_autorecover(db)
        action = rec_res.get("action")
        if action in ("DEFENSIVE_RECOVERY", "DEFENSIVE_AND_VAULT_ROLLBACK"):
            sev = "CRITICAL" if action == "DEFENSIVE_AND_VAULT_ROLLBACK" else "WARNING"
            await record_admin_alert_async(
                db,
                category="ML_AUTO_RECOVERY",
                subsystem="ML_OPS",
                severity=sev,
                title=f"ML Auto-Recovery Activated ({action})",
                detail=(
                    f"Mode: {rec_res.get('recovery_mode')} | "
                    f"Rollback: {rec_res.get('rollback_tag') or 'None'} | "
                    f"Metrics: {rec_res.get('rolling_metrics')}"
                ),
                suggested_action="Inspect Admin Model Ops Scorecard & recent matured Swing Audit outcomes.",
                metadata={"tune": tune_res, "recovery": rec_res},
            )
        return {"autotune": tune_res, "recovery": rec_res}


@celery_app.task(name="backend.tasks.auto_learning_tasks.daily_bayesian_autotune_and_recovery")
def daily_bayesian_autotune_and_recovery():
    """Post-market (18:45 IST) Bayesian Queue B update + live health/drift auto-recovery check."""
    logger.info("Running daily Bayesian Queue B autotune & live health recovery...")
    return run_in_worker_loop(_run_daily_autotune_and_recovery_async())


@celery_app.task(name="backend.tasks.auto_learning_tasks.weekly_gated_ensemble_retrain")
def weekly_gated_ensemble_retrain():
    """Sunday 02:00 IST off-hours LightGBM/Calibrator retrain behind Vault backup + Blind OOS Gatekeeper."""
    from backend.services.ml.auto_learning_service import run_gated_weekend_retrain

    logger.info("Starting weekly gated ensemble retrain (off-hours CPU bounded)...")
    res = run_gated_weekend_retrain(retrain_trees=True, calibrate_only=False)
    logger.info("Weekly gated ensemble retrain finished: %s", res.get("status"))
    return res
