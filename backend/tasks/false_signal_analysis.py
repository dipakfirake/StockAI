"""False Signal Analysis Task - Phase 9."""

import asyncio
from datetime import datetime, timezone, timedelta
from backend.celery_app import celery_app
from backend.core.celery_async import run_in_worker_loop
from backend.core.logging_config import get_logger

logger = get_logger(__name__)

@celery_app.task(name="backend.tasks.false_signal_analysis.analyze_predictions")
def analyze_predictions():
    """
    Periodically analyzes the PredictionArchive table to find incorrect predictions,
    mark them, and generate basic root cause reasons (e.g. news event, high volatility).
    """
    logger.info("Starting False Signal Analysis...")
    try:
        run_in_worker_loop(_analyze_async())
        return {"status": "Analysis complete"}
    except Exception as e:
        logger.error(f"False signal analysis failed: {e}")
        return {"error": str(e)}

async def _analyze_async():
    from backend.core.database import AsyncSessionLocal
    from backend.models.prediction_archive import PredictionArchive
    from backend.data.ingestion.bhavcopy_service import bhavcopy_service
    from sqlalchemy import select
    import numpy as np

    async with AsyncSessionLocal() as db:
        threshold_date = datetime.now(timezone.utc) - timedelta(days=1)
        stmt = select(PredictionArchive).where(
            PredictionArchive.is_correct == None,
            PredictionArchive.created_at <= threshold_date,
        )
        predictions = (await db.execute(stmt)).scalars().all()
        if not predictions:
            return {"evaluated": 0, "brier": None}

        syms = list({str(p.symbol) for p in predictions if getattr(p, "symbol", None)})
        local_candles = await bhavcopy_service.prefetch_local_daily_candles(syms, lookback_days=30)

        brier_terms = []
        hits = 0
        evaluated = 0
        for pred in predictions:
            try:
                bars = local_candles.get(pred.symbol) or []
                if not bars:
                    continue
                current_price = float(bars[-1].get("close") or 0.0)
                feats = pred.features_snapshot if isinstance(pred.features_snapshot, dict) else {}
                last_price = float(feats.get("last_price") or 0.0)
                if last_price <= 0 or current_price <= 0:
                    continue

                pct_change = (current_price - last_price) / last_price
                actual_direction = "BULLISH" if pct_change > 0.01 else "BEARISH" if pct_change < -0.01 else "NEUTRAL"
                pred.actual_outcome = actual_direction
                pred.is_correct = (pred.predicted_value == actual_direction)
                evaluated += 1
                if pred.is_correct:
                    hits += 1

                conf = float(np.clip(float(pred.confidence or 0.5), 0.01, 0.99))
                brier_terms.append((conf - (1.0 if pred.is_correct else 0.0)) ** 2)

                if not pred.is_correct:
                    vix_v = float(feats.get("vix_norm", 0.0) or 0.0)
                    if vix_v > 0.6:
                        pred.error_reason = "HIGH_VIX_REGIME"
                    elif abs(pct_change) > 0.03:
                        pred.error_reason = "GAP_REVERSAL"
                    elif float(pred.confidence or 0.0) > 0.75:
                        pred.error_reason = "OVERCONFIDENT_CHOP_STOPOUT"
                    else:
                        pred.error_reason = "CHOP_STOPOUT"
                    logger.info(
                        "False signal flagged for %s: predicted=%s actual=%s reason=%s",
                        pred.symbol,
                        pred.predicted_value,
                        actual_direction,
                        pred.error_reason,
                    )
            except Exception as e:
                logger.error(f"Failed evaluating prediction {pred.id}: {e}")

        await db.commit()
        avg_brier = round(float(np.mean(brier_terms)), 4) if brier_terms else None
        hit_rate = round(hits / max(1, evaluated) * 100.0, 2) if evaluated else None
        logger.info("Evaluated %d archived predictions (hit_rate=%s%%, brier=%s).", evaluated, hit_rate, avg_brier)
        return {"evaluated": evaluated, "hit_rate_pct": hit_rate, "brier": avg_brier}
