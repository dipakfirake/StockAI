"""Market data Celery tasks — periodic OHLCV ingestion."""

import asyncio
from backend.celery_app import celery_app
from backend.core.celery_async import run_in_worker_loop
from backend.core.logging_config import get_logger
from backend.data.ingestion.nse_scraper import nse_scraper

logger = get_logger(__name__)


@celery_app.task(name="backend.tasks.market_tasks.ingest_watchlist_stocks", bind=True, max_retries=3)
def ingest_watchlist_stocks(self):
    """
    Ingest latest OHLCV candles for all watchlisted stocks.
    Respects market hours — does nothing outside 09:15–15:30 IST on trading days.
    """
    if not nse_scraper.is_market_open():
        logger.debug("Market closed — skipping ingestion")
        return {"skipped": True, "reason": "Market closed"}

    try:
        from backend.data.ingestion.candle_ingestion import ingest_candles, NSE_NIFTY50_SYMBOLS
        async def _run_all():
            total_inserted = 0
            batch_size = 5
            for i in range(0, len(NSE_NIFTY50_SYMBOLS), batch_size):
                batch = NSE_NIFTY50_SYMBOLS[i:i + batch_size]
                results = await asyncio.gather(*[ingest_candles(sym, "1d", period="5d") for sym in batch], return_exceptions=True)
                for r in results:
                    if isinstance(r, int):
                        total_inserted += r
                await asyncio.sleep(0.5)
            return total_inserted
        total = run_in_worker_loop(_run_all())
        logger.info(f"Ingestion task: {total} candles updated")
        return {"inserted": total}
    except Exception as e:
        logger.error(f"Ingestion task failed: {e}")
        raise self.retry(exc=e, countdown=30)


@celery_app.task(name="backend.tasks.market_tasks.end_of_day_processing")
def end_of_day_processing():
    """End-of-day: generate daily signals, clear caches, and prepare for next day."""
    logger.info("Running end-of-day processing")
    
    # Run async logic
    try:
        run_in_worker_loop(_eod_processing_async())
        return {"status": "EOD processing complete"}
    except Exception as e:
        logger.error(f"EOD processing failed: {e}")
        return {"error": str(e)}

async def _eod_processing_async():
    from backend.core.cache import get_redis
    from backend.data.ingestion.candle_ingestion import NSE_NIFTY50_SYMBOLS, ingest_candles
    from backend.services.market_data import market_data_service
    from backend.services.indicators import indicator_service
    
    # 1. Clear transient price/candle/screener caches selectively WITHOUT flushdb()
    # Preserves fyers_creds, fyers:daily_count:*, fyers:rate_limit:*, info:*, news_v3:*, ai_quota:*, revoked_jti:*
    try:
        r = await get_redis()
        cleared_keys = 0
        for pat in ("quote:*", "candles:*", "candles_daily_base:*", "candles_series:*", "market:*", "stock:insight:*", "screener_analysis:*", "screener_results_*"):
            batch = []
            async for k in r.scan_iter(match=pat, count=200):
                batch.append(k)
                if len(batch) >= 200:
                    await r.delete(*batch)
                    cleared_keys += len(batch)
                    batch.clear()
            if batch:
                await r.delete(*batch)
                cleared_keys += len(batch)
        logger.info(f"EOD: Selectively cleared {cleared_keys} transient market cache keys (preserved creds, rate limits & 12h fundamentals)")
    except Exception as e:
        logger.warning(f"EOD: Could not flush selective Redis caches: {e}")
        
    # 2. Ingest one final time for the day to get the true EOD candle
    total_inserted = 0
    for sym in NSE_NIFTY50_SYMBOLS:
        inserted = await ingest_candles(sym, "1d", period="1d")
        total_inserted += inserted
        
        # 3. Pre-compute and cache indicators so morning load is fast
        candles = await market_data_service.fetch_candles(sym, "1d", limit=100)
        if len(candles) >= 30:
            indicator_service.compute_all(candles)
            
        await asyncio.sleep(1.5)
            
    logger.info(f"EOD: Re-ingested {total_inserted} candles and pre-computed indicators")


@celery_app.task(name="backend.tasks.market_tasks.analyze_market_bulk")
def analyze_market_bulk():
    """Run the AI Screener on a large basket of stocks and cache the results."""
    logger.info("Running bulk market analysis...")
    try:
        results = run_in_worker_loop(_analyze_market_bulk_async())
        count = len(results.get("all_results", [])) if isinstance(results, dict) else (len(results) if isinstance(results, list) else 0)
        return {"status": "Bulk analysis complete", "stocks_analyzed": count}
    except Exception as e:
        logger.error(f"Bulk analysis failed: {e}")
        return {"error": str(e)}

async def _analyze_market_bulk_async():
    from backend.services.screener import ScreenerService
    from backend.core.cache import cache_get, cache_set
    from backend.data.ingestion.candle_ingestion import NSE_NIFTY50_SYMBOLS
    from backend.data.ingestion.nse_scraper import nse_scraper

    # Yield if an interactive user Swing Screener scan is actively running
    if await cache_get("screener:interactive_active"):
        existing_bulk = await cache_get("screener:bulk:latest")
        if existing_bulk:
            logger.info("Interactive user scan active; deferring background bulk market analysis.")
            return existing_bulk

    # Skip redundant bulk full-basket refreshes outside live market hours if Redis already holds a snapshot
    if not nse_scraper.is_market_open():
        existing_bulk = await cache_get("screener:bulk:latest")
        has_warm_dict = isinstance(existing_bulk, dict) and bool(existing_bulk.get("all_results") or existing_bulk.get("all_stocks") or existing_bulk.get("buy_stocks"))
        has_warm_list = isinstance(existing_bulk, list) and len(existing_bulk) > 0
        if has_warm_dict or has_warm_list:
            logger.info("Market closed and bulk screener snapshot already warm in Redis; skipping heavy recompute.")
            return existing_bulk

    # Run the screener on a large subset (using NIFTY 50 for stability, can be expanded to 500)
    screener_results = await ScreenerService.run_screener(NSE_NIFTY50_SYMBOLS, force_refresh=True, pace_seconds=0.30)

    # Save the entire massive JSON payload to Redis
    await cache_set("screener:bulk:latest", screener_results, ttl=3600)
    total_cnt = len(screener_results.get("all_results", [])) if isinstance(screener_results, dict) else len(screener_results or [])
    logger.info(f"Bulk analysis finished for {total_cnt} stocks and cached to Redis")
    return screener_results


@celery_app.task(name="backend.tasks.market_tasks.run_sector_screener_task", bind=True)
def run_sector_screener_task(self, sector: str = "NIFTY_50", force_refresh: bool = True, job_id: str = None):
    """
    Dedicated Celery task that executes full-pipeline AI screening for a sector universe
    in the background worker container, keeping Uvicorn at 0% CPU and zero timeouts.
    """
    logger.info(f"Celery executing sector screener for {sector} (job_id: {job_id})...")
    try:
        results = run_in_worker_loop(_run_sector_screener_async(sector=sector, force_refresh=force_refresh, job_id=job_id))
        return {
            "status": "success",
            "sector": sector,
            "job_id": job_id,
            "stocks_analyzed": len(results.get("all_results", []) if isinstance(results, dict) else []),
        }
    except Exception as e:
        logger.error(f"Celery sector screener failed for {sector}: {e}")
        if job_id:
            try:
                from backend.core.cache import cache_set
                from backend.services.screener import ScreenerService
                run_in_worker_loop(cache_set(f"screener_job:{job_id}", {
                    "job_id": job_id,
                    "sector": sector,
                    "status": "failed",
                    "stage": "Worker failed",
                    "error": str(e),
                    "updated_at": ScreenerService._now_iso(),
                }, ttl=600))
            except Exception:
                pass
        return {"error": str(e)}


async def _run_sector_screener_async(sector: str, force_refresh: bool, job_id: str = None):
    from backend.services.screener import ScreenerService, SECTOR_UNIVERSES, NIFTY_UNIVERSE
    from backend.core.cache import cache_get
    from backend.data.ingestion.nse_scraper import nse_scraper

    norm_sector = sector.upper().replace(" ", "_") if sector else "DEFAULT"
    symbols = SECTOR_UNIVERSES.get(norm_sector, NIFTY_UNIVERSE)

    # Background beat pre-warming (job_id is None): skip when interactive scan active or cache already warm
    if not job_id:
        if await cache_get("screener:interactive_active"):
            warm_snapshot = await cache_get(f"screener_results_{norm_sector}")
            if isinstance(warm_snapshot, dict) and warm_snapshot.get("all_results"):
                logger.info(f"Interactive scan active; skipping beat pre-warm for {norm_sector}.")
                return warm_snapshot

        if not nse_scraper.is_market_open():
            warm_snapshot = await cache_get(f"screener_results_{norm_sector}")
            if isinstance(warm_snapshot, dict) and warm_snapshot.get("all_results"):
                logger.info(f"Market closed and sector cache warm for {norm_sector}; skipping beat pre-warm.")
                return warm_snapshot

        return await ScreenerService.run_screener(
            symbols=symbols,
            sector=norm_sector,
            force_refresh=force_refresh,
            pace_seconds=0.20,
        )

    # Interactive scan with job_id: skip if already completed/claimed by API rescue worker
    existing = await cache_get(f"screener_job:{job_id}")
    if isinstance(existing, dict) and (
        existing.get("status") in ("completed", "failed")
        or (existing.get("worker") and existing.get("worker") != "celery")
    ):
        logger.info(f"Scan job {job_id} already handled by {existing.get('worker') or existing.get('status')}; Celery exiting cleanly.")
        return existing.get("result", {}) if isinstance(existing.get("result"), dict) else {}

    if not await ScreenerService._claim_scan_job(job_id, "celery"):
        logger.info(f"Scan job {job_id} already claimed by API rescue worker; Celery exiting cleanly.")
        existing = await cache_get(f"screener_job:{job_id}")
        return existing.get("result", {}) if isinstance(existing, dict) else {}

    return await ScreenerService._execute_claimed_scan_job(
        job_id=job_id,
        symbols=None if norm_sector in ("ALL_LIQUID_INDIA", "ALL_INDIA_HIGH_PROFIT", "ALL_INDIA_STRICT_PRETRIGGER") else symbols,
        norm_sector=norm_sector,
        force_refresh=force_refresh,
        worker_label="celery",
        pace_seconds=0.05,
    )


@celery_app.task(name="backend.tasks.market_tasks.sync_daily_bhavcopy_task")
def sync_daily_bhavcopy_task(max_trading_days: int = 5):
    """Sync official NSE & BSE EOD Bhavcopy archives into `stocks` and `candles` tables."""
    try:
        from backend.data.ingestion.bhavcopy_service import bhavcopy_service
        return run_in_worker_loop(bhavcopy_service.sync_recent_bhavcopy(max_trading_days=max_trading_days))
    except Exception as exc:
        logger.error(f"Daily Bhavcopy sync failed: {exc}")
        return {"error": str(exc)}


@celery_app.task(name="backend.tasks.market_tasks.prewarm_top_fno_chains")
def prewarm_top_fno_chains():
    """U-172: Pre-warm top liquid index option chains during market hours (<= 1 req/min budget)."""
    try:
        from backend.data.ingestion.nse_scraper import nse_scraper
        if not nse_scraper.is_market_open():
            return {"skipped": "market_closed"}

        async def _warm():
            from backend.services.options_chain_feeder import fetch_option_chain
            warmed = []
            for sym in ("^NSEI", "^NSEBANK"):
                res = await fetch_option_chain(sym)
                if isinstance(res, dict) and res.get("chain"):
                    warmed.append(sym)
            return {"warmed": warmed}

        return run_in_worker_loop(_warm())
    except Exception as exc:
        logger.debug(f"F&O chain prewarm skipped: {exc}")
        return {"error": str(exc)}

