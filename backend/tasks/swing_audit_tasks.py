"""Celery tasks for automated EOD Swing Screener scan & 11-day Swing Trade Audit updates."""

import asyncio
import concurrent.futures
from backend.celery_app import celery_app
from backend.core.celery_async import run_in_worker_loop
from backend.core.logging_config import get_logger

logger = get_logger(__name__)


def _run_async(coro):
    """Safely execute coroutine on the persistent Celery worker event loop."""
    return run_in_worker_loop(coro)


async def run_eod_screener_and_audit_sync_async():
    """
    Asynchronous implementation of automated End-of-Day (EOD) Market Close Pipeline:
    1. Runs fresh market scan via Swing Screener on liquid market symbols.
    2. Auto-catalogs high-conviction swing recommendations (score >= 70) into active 11-day audit cycle.
    3. Executes 'Sync 11-Day Prices' (update_daily_prices) to evaluate today's closing prices,
       stops, targets, and Coupled Ratchet thresholds.
    4. Generates a freshly stamped .xlsx audit workbook with up-to-the-minute PnL.
    """
    from backend.core.database import AsyncSessionLocal
    from backend.services.screener import ScreenerService
    from backend.services.swing_audit_service import swing_audit_service
    from backend.data.ingestion.candle_ingestion import NSE_NIFTY50_SYMBOLS

    # Phase 1: Fresh market scan across ALL screener sectors (Nifty 50, Banking, IT, Auto, Pharma, Energy, FMCG, Metal, Midcap, Smallcap, Microcap)
    logger.info("EOD Pipeline Step 1/3: Running fresh multi-sector Swing Screener scan across all universes...")
    screener_data = await ScreenerService.run_all_sectors_screener(force_refresh=True, min_score=74.0, pace_seconds=0.30)
    buy_candidates = screener_data.get("buy_stocks", []) if isinstance(screener_data, dict) else []
    logger.info(f"EOD Pipeline: Found {len(buy_candidates)} BUY candidate(s) across all {screener_data.get('total_scanned', 0)} symbols scanned.")

    cataloged_count = 0
    async with AsyncSessionLocal() as db:
        # Phase 2: Auto-catalog high-conviction setups passing Sector RRG Gate, Profit-First Gate & Macro Crash Lock (`U-035`, `U-050`)
        logger.info("EOD Pipeline Step 2/3: Cataloging qualifying BUY setups into active audit cycle...")
        global_regime = str((screener_data or {}).get("macro_regime") or "NORMAL").upper()
        by_sector = {}
        for item in buy_candidates:
            score_val = float(item.get("total_score", 0.0) or 0.0)
            rrg_quad = str(item.get("sector_rrg_quadrant") or "").upper()
            cal_win = float(item.get("calibrated_win_prob") or 0.0)
            item_regime = str(item.get("macro_regime") or global_regime).upper()
            if rrg_quad == "LAGGING":
                logger.info(f"Sector-Index Gate skipped {item.get('symbol')} in LAGGING sector {item.get('sector')}.")
                continue
            if item_regime in ("CHOP_RANGE", "HIGH_VOL_EXPANSION", "BEAR_DISTRIBUTION") and (score_val < 78.0 or cal_win < 0.58):
                logger.info(f"Regime Quality Gate skipped {item.get('symbol')} in {item_regime} (score={score_val:.1f}, win={cal_win:.2f}).")
                continue
            if score_val >= 74.0 and item.get("trade_plan") and item.get("symbol"):
                sec = item.get("sector") or "Nifty 50 (Benchmark)"
                by_sector.setdefault(sec, []).append(item)

        # Select top setups per healthy sector (excluding lagging sectors)
        top_candidates = []
        for sec_name, candidates in by_sector.items():
            candidates.sort(key=lambda x: float(x.get("total_score", 0.0) or 0.0), reverse=True)
            top_candidates.extend(candidates[:2])

        # Sort overall list by score descending
        top_candidates.sort(key=lambda x: float(x.get("total_score", 0.0) or 0.0), reverse=True)

        # Phase 2: Consecutive-SL cooldown check + auto-catalog into active cycle (single EOD price sync in Phase 3)
        from backend.services.swing_audit_service import SwingAuditService
        closing_window = await SwingAuditService.is_closing_window_active(db)
        if closing_window or bool(screener_data.get("crash_lock_active") if isinstance(screener_data, dict) else False):
            logger.info("EOD Pipeline: Closing window or Macro Crash Lock active; deferring new EOD BUY cataloging cleanly.")
            filtered_candidates = []
        else:
            filtered_candidates = await SwingAuditService.filter_cooldown_symbols(db, top_candidates)
        for item in filtered_candidates:
            try:
                score = float(item.get("total_score", 0.0) or 0.0)
                plan = item.get("trade_plan")
                sym = item.get("symbol")
                sec = item.get("sector")
                m_reg = item.get("macro_regime") or (screener_data.get("macro_regime") if isinstance(screener_data, dict) else None)
                await swing_audit_service.track_swing_trade(
                    db=db,
                    symbol=sym,
                    trade_plan=plan,
                    company_name=item.get("name") or sym,
                    total_score=score,
                    sector=sec,
                    macro_regime=m_reg,
                    defer_price_sync=True,
                )
                cataloged_count += 1
            except Exception as cat_err:
                logger.warning(f"Could not auto-catalog {item.get('symbol')}: {cat_err}")

        # Phase 3: Sync 11-Day Prices across all active trades & generate Excel workbook
        logger.info("EOD Pipeline Step 3/3: Synchronizing 11-day prices and generating Excel workbook...")
        sync_result = await swing_audit_service.update_daily_prices(db)
        logger.info(f"EOD Pipeline complete. Cataloged: {cataloged_count}, Sync result: {sync_result}")
        return {
            "status": "success",
            "screener_candidates": len(buy_candidates),
            "cataloged_count": cataloged_count,
            "sync_result": sync_result
        }


@celery_app.task(name="backend.tasks.swing_audit_tasks.run_eod_screener_and_audit_sync")
def run_eod_screener_and_audit_sync():
    """
    Automated End-of-Day (EOD) Market Close Pipeline Celery Task (runs Mon-Fri at 15:35 IST / 10:05 UTC).
    """
    logger.info("Starting automated EOD Swing Screener scan & 11-day Audit sync pipeline...")
    try:
        return _run_async(run_eod_screener_and_audit_sync_async())
    except Exception as e:
        logger.error(f"EOD Screener & Audit sync pipeline failed: {e}", exc_info=True)
        return {"status": "error", "error": str(e)}


@celery_app.task(name="backend.tasks.swing_audit_tasks.sync_swing_trade_audits")
def sync_swing_trade_audits():
    """
    Direct price synchronization task (runs daily at 15:45 IST).
    Updates price milestones (Day 1..11), triggers SL / Target executions,
    calculates cycle PnL, and updates the Excel audit report.
    """
    logger.info("Starting automated 11-day Swing Trade Audit price sync...")
    try:
        from backend.core.database import AsyncSessionLocal
        from backend.services.swing_audit_service import swing_audit_service

        async def _run():
            async with AsyncSessionLocal() as db:
                return await swing_audit_service.update_daily_prices(db)

        return _run_async(_run())
    except Exception as e:
        logger.error(f"Swing Audit sync failed: {e}")
        return {"error": str(e)}
