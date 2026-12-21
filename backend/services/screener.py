"""
AI Swing Trade Screener Service
Scans top market stocks, analyzes technicals, fundamentals, and NLP sentiment,
and generates strict institutional-grade trade setups with defined risk/reward.
"""

from __future__ import annotations

import os
import asyncio
import inspect
import time as time_mod
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Optional
import numpy as np

from backend.core.logging_config import get_logger
from backend.core.cache import cache_delete, cache_get, cache_set
from backend.core.cache_manager import cache_manager
from backend.core.executors import run_in_ml_executor
from backend.core.market_hours import get_dynamic_screener_ttl
from backend.services.market_data import market_data_service
from backend.services.indicators import indicator_service, candles_to_df
from backend.services.signals import signal_engine
from backend.services.nlp_engine import nlp_engine_service
from backend.services.ai_engine import ai_engine_service

logger = get_logger(__name__)

# Sector Universes for targeted market screening (exactly 11 canonical keys; Stage 1-2 Bhavcopy funnel
# scans 100% of matching active stocks in PostgreSQL and falls back to these expanded liquid rosters)
SECTOR_UNIVERSES: dict[str, list[str]] = {
    "NIFTY_50": [
        "RELIANCE.NS", "TCS.NS", "HDFCBANK.NS", "ICICIBANK.NS", "INFY.NS",
        "ITC.NS", "SBIN.NS", "BHARTIARTL.NS", "HINDUNILVR.NS", "LT.NS",
        "AXISBANK.NS", "KOTAKBANK.NS", "MARUTI.NS", "SUNPHARMA.NS", "TITAN.NS",
        "ULTRACEMCO.NS", "ASIANPAINT.NS", "NTPC.NS", "TMPV.NS", "BAJFINANCE.NS",
        "POWERGRID.NS", "M&M.NS", "ADANIENT.NS", "TATASTEEL.NS", "COALINDIA.NS",
        "JSWSTEEL.NS", "HCLTECH.NS", "BAJAJFINSV.NS", "ONGC.NS", "GRASIM.NS",
        "TECHM.NS", "NESTLEIND.NS", "HDFCLIFE.NS", "BRITANNIA.NS", "ADANIPORTS.NS",
        "SBILIFE.NS", "DRREDDY.NS", "EICHERMOT.NS", "INDUSINDBK.NS", "WIPRO.NS",
        "CIPLA.NS", "DIVISLAB.NS", "BPCL.NS", "TATACONSUM.NS", "APOLLOHOSP.NS",
        "HEROMOTOCO.NS", "BAJAJ-AUTO.NS", "HINDALCO.NS", "LTM.NS", "BEL.NS",
    ],
    "BANKING": [
        "HDFCBANK.NS", "ICICIBANK.NS", "SBIN.NS", "KOTAKBANK.NS", "AXISBANK.NS",
        "INDUSINDBK.NS", "AUBANK.NS", "BANDHANBNK.NS", "BANKBARODA.NS", "PNB.NS",
        "CANBK.NS", "UNIONBANK.NS", "INDIANB.NS", "BANKINDIA.NS", "FEDERALBNK.NS",
        "IDFCFIRSTB.NS", "RBLBANK.NS", "KARURVYSYA.NS", "BAJFINANCE.NS", "BAJAJFINSV.NS",
        "JIOFIN.NS", "SHRIRAMFIN.NS", "CHOLAFIN.NS", "MUTHOOTFIN.NS", "RECLTD.NS",
        "PFC.NS", "HDFCLIFE.NS", "SBILIFE.NS", "ICICIPRULI.NS", "ICICIGI.NS",
    ],
    "IT": [
        "TCS.NS", "INFY.NS", "HCLTECH.NS", "WIPRO.NS", "TECHM.NS",
        "LTM.NS", "COFORGE.NS", "PERSISTENT.NS", "MPHASIS.NS", "LTTS.NS",
        "OFSS.NS", "TATAELXSI.NS", "KPITTECH.NS", "BSOFT.NS", "CYIENT.NS",
        "ZENSARTECH.NS", "SONATSOFTW.NS", "HAPPSTMNDS.NS", "INTELLECT.NS", "NEWGEN.NS",
        "MASTEK.NS", "TANLA.NS",
    ],
    "AUTO": [
        "TMPV.NS", "TMCV.NS", "MARUTI.NS", "M&M.NS", "BAJAJ-AUTO.NS",
        "EICHERMOT.NS", "HEROMOTOCO.NS", "TVSMOTOR.NS", "ASHOKLEY.NS", "ESCORTS.NS",
        "MOTHERSON.NS", "BOSCHLTD.NS", "BHARATFORG.NS", "BALKRISIND.NS", "MRF.NS",
        "APOLLOTYRE.NS", "CEATLTD.NS", "EXIDEIND.NS", "ARE&M.NS", "ENDURANCE.NS",
        "UNOMINDA.NS", "SONACOMS.NS", "TIINDIA.NS", "SUNDRMFAST.NS",
    ],
    "PHARMA": [
        "SUNPHARMA.NS", "DRREDDY.NS", "CIPLA.NS", "DIVISLAB.NS", "APOLLOHOSP.NS",
        "LUPIN.NS", "AUROPHARMA.NS", "TORNTPHARM.NS", "ALKEM.NS", "BIOCON.NS",
        "GLENMARK.NS", "ZYDUSLIFE.NS", "LAURUSLABS.NS", "SYNGENE.NS", "IPCALAB.NS",
        "MAXHEALTH.NS", "FORTIS.NS", "LALPATHLAB.NS", "METROPOLIS.NS", "ABBOTINDIA.NS",
        "AJANTPHARM.NS", "NATCOPHARM.NS", "GRANULES.NS", "JUBLPHARMA.NS",
    ],
    "ENERGY": [
        "RELIANCE.NS", "NTPC.NS", "POWERGRID.NS", "ONGC.NS", "BPCL.NS",
        "COALINDIA.NS", "IOC.NS", "GAIL.NS", "HINDPETRO.NS", "TATAPOWER.NS",
        "ADANIPOWER.NS", "ADANIGREEN.NS", "JSWENERGY.NS", "NHPC.NS", "SJVN.NS",
        "TORNTPOWER.NS", "CESC.NS", "IEX.NS", "PETRONET.NS", "IGL.NS",
        "MGL.NS", "GUJGASLTD.NS", "OIL.NS", "ENGINERSIN.NS",
    ],
    "FMCG": [
        "ITC.NS", "HINDUNILVR.NS", "NESTLEIND.NS", "BRITANNIA.NS", "TATACONSUM.NS",
        "DABUR.NS", "MARICO.NS", "GODREJCP.NS", "COLPAL.NS", "PIDILITIND.NS",
        "VBL.NS", "UNITDSPR.NS", "UBL.NS", "EMAMILTD.NS", "BIKAJI.NS",
        "PGHH.NS", "RADICO.NS", "JYOTHYLAB.NS", "JUBLFOOD.NS", "TRENT.NS",
        "TITAN.NS", "ASIANPAINT.NS", "BERGEPAINT.NS", "DMART.NS",
    ],
    "METAL": [
        "TATASTEEL.NS", "JSWSTEEL.NS", "HINDALCO.NS", "VEDL.NS", "JINDALSTEL.NS",
        "NMDC.NS", "NATIONALUM.NS", "SAIL.NS", "HINDZINC.NS", "APLAPOLLO.NS",
        "RATNAMANI.NS", "WELCORP.NS", "JINDALSAW.NS", "MOIL.NS", "JSL.NS",
        "GRAVITA.NS", "SHYAMMETL.NS", "MAHSEAMLES.NS", "HINDCOPPER.NS", "COALINDIA.NS",
    ],
    "MID_CAP": [
        "POLYCAB.NS", "DIXON.NS", "PERSISTENT.NS", "COFORGE.NS", "CAMS.NS",
        "FEDERALBNK.NS", "BEL.NS", "CUMMINSIND.NS", "GODREJPROP.NS", "PIIND.NS",
        "ASTRAL.NS", "SUPREMEIND.NS", "VOLTAS.NS", "BLUESTARCO.NS", "SRF.NS",
        "DEEPAKNTR.NS", "NAVINFLUOR.NS", "AARTIIND.NS", "LTTS.NS", "MPHASIS.NS",
        "CONCOR.NS", "BHEL.NS", "HAL.NS", "MAZDOCK.NS", "COCHINSHIP.NS",
        "SOLARINDS.NS", "PRESTIGE.NS", "OBEROIRLTY.NS",
    ],
    "SMALL_CAP": [
        "SUZLON.NS", "CDSL.NS", "BSE.NS", "ANGELONE.NS", "KAYNES.NS",
        "KALYANKJIL.NS", "RBLBANK.NS", "BSOFT.NS", "ZENTEC.NS", "CYIENT.NS",
        "KEI.NS", "RRKABEL.NS", "DATAPATTNS.NS", "TEJASNET.NS", "CREDITACC.NS",
        "KARURVYSYA.NS", "CHAMBLFERT.NS", "DEEPAKFERT.NS", "GNFC.NS", "NBCC.NS",
        "RVNL.NS", "IRFC.NS", "HUDCO.NS", "KPIL.NS", "KEC.NS", "INOXWIND.NS",
    ],
    "MICRO_CAP": [
        "HFCL.NS", "RAILTEL.NS", "RITES.NS", "SOUTHBANK.NS", "UJJIVANSFB.NS",
        "MMTC.NS", "IFCI.NS", "JKTYRE.NS", "GPPL.NS", "GABRIEL.NS",
        "NCC.NS", "IRCON.NS", "IOB.NS", "UCOBANK.NS", "CENTRALBK.NS",
        "MAHABANK.NS", "J&KBANK.NS", "EQUITASBNK.NS", "FIVESTAR.NS", "PRAJIND.NS",
        "TRITURBINE.NS", "GESHIP.NS",
    ],
}

# Strict cap on shortlisted BUY setups per scan category (0..5 highest-conviction setups only)
MAX_BUY_SHORTLIST = 5

# Default highly liquid Nifty universe
NIFTY_UNIVERSE = SECTOR_UNIVERSES["NIFTY_50"]

SECTOR_DISPLAY_NAMES: dict[str, str] = {
    "NIFTY_50": "Nifty 50 (Benchmark)",
    "BANKING": "Banking & Financials",
    "IT": "IT & Technology",
    "AUTO": "Automotive & Ancillaries",
    "PHARMA": "Pharma & Healthcare",
    "ENERGY": "Energy & Utilities",
    "FMCG": "FMCG & Consumer",
    "METAL": "Metals & Mining",
    "MID_CAP": "Midcap Growth",
    "SMALL_CAP": "Smallcap Momentum",
    "MICRO_CAP": "Microcap High-Beta (Liquid Floor)",
    "ALL_LIQUID_INDIA": "All NSE & BSE Liquid Funnel",
    "ALL_INDIA_HIGH_PROFIT": "Best Entry & High Profit (All India)",
    "ALL_INDIA_STRICT_PRETRIGGER": "Strict Pre-Trigger Only (All India)",
}


def resolve_stock_sector(symbol: str, raw_sector: Optional[str] = None) -> str:
    """Maps a stock symbol to its canonical display sector from SECTOR_UNIVERSES."""
    clean = symbol.replace(".NS", "").replace(".BO", "").strip().upper()
    # Check specific industry sectors first so e.g. HDFCBANK maps to Banking & Financials before generic Nifty 50
    priority_order = [k for k in SECTOR_UNIVERSES.keys() if k != "NIFTY_50"] + ["NIFTY_50"]
    for sec_key in priority_order:
        sym_list = SECTOR_UNIVERSES[sec_key]
        for s in sym_list:
            if s.replace(".NS", "").replace(".BO", "").strip().upper() == clean:
                return SECTOR_DISPLAY_NAMES.get(sec_key, sec_key)
    if raw_sector and raw_sector.strip() and raw_sector != "N/A":
        return raw_sector.strip()
    return "Nifty 50 (Benchmark)"


def _strip_bloat_from_result(result_obj: Any) -> Any:
    """Strip internal 48-float feature vectors from screener polling job payloads."""
    if not isinstance(result_obj, dict):
        return result_obj
    trimmed = dict(result_obj)
    for bucket in ("buy_stocks", "sell_stocks", "hold_stocks", "all_results"):
        items = trimmed.get(bucket)
        if isinstance(items, list):
            cleaned_items = []
            for item in items:
                if isinstance(item, dict) and isinstance(item.get("ml_score"), dict) and "latest_feature_vector" in item["ml_score"]:
                    item_copy = dict(item)
                    ml_copy = dict(item["ml_score"])
                    ml_copy.pop("latest_feature_vector", None)
                    item_copy["ml_score"] = ml_copy
                    cleaned_items.append(item_copy)
                else:
                    cleaned_items.append(item)
            trimmed[bucket] = cleaned_items
    return trimmed


class ScreenerService:
    _scan_jobs: dict[str, dict] = {}
    _active_sector_jobs: dict[str, str] = {}
    _scan_bg_tasks: set[asyncio.Task] = set()
    _local_claimed_jobs: dict[str, str] = {}
    _claim_redis_down_until: float = 0.0
    _ACTIVE_JOB_STALE_SECONDS: float = 45.0
    _POLL_JOB_STALE_SECONDS: float = 90.0
    _WATCHDOG_DELAY_SECONDS: float = 4.5

    @staticmethod
    def _now_iso() -> str:
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _is_job_stale(job: Optional[dict], stale_after_seconds: float = 45.0) -> bool:
        if not isinstance(job, dict):
            return True
        if job.get("status") not in ("queued", "running"):
            return False
        ts_raw = job.get("updated_at") or job.get("started_at")
        if not ts_raw:
            return False
        if not isinstance(ts_raw, str):
            return True
        try:
            dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return (datetime.now(timezone.utc) - dt).total_seconds() > stale_after_seconds
        except Exception:
            return True

    @staticmethod
    async def _claim_scan_job(job_id: str, owner: str) -> bool:
        """
        Atomically claim execution ownership of `job_id` across API & Celery processes
        using Redis SET NX so Celery and the 4.5s Uvicorn watchdog never duplicate work.
        """
        from backend.core import cache as core_cache

        now_m = time_mod.monotonic()
        # If cache_get was mocked in isolated unit tests or Redis was recently unreachable, use fast in-memory claim
        if cache_get is core_cache.cache_get and now_m >= ScreenerService._claim_redis_down_until:
            try:
                r = await core_cache.get_redis()
                if r is not None:
                    acquired = await asyncio.wait_for(
                        r.set(f"screener_job_claim:{job_id}", owner, nx=True, ex=240),
                        timeout=0.25,
                    )
                    if acquired:
                        ScreenerService._local_claimed_jobs[job_id] = owner
                        return True
                    existing_owner = await asyncio.wait_for(r.get(f"screener_job_claim:{job_id}"), timeout=0.25)
                    return existing_owner == owner
            except Exception:
                ScreenerService._claim_redis_down_until = now_m + 5.0

        existing = ScreenerService._local_claimed_jobs.get(job_id)
        if existing is None or existing == owner:
            ScreenerService._local_claimed_jobs[job_id] = owner
            return True
        return False

    @staticmethod
    async def _persist_scan_job(job_state: dict, ttl: int = 900) -> dict:
        """Persist lightweight scan job progress/state to in-memory mirror and Redis safely."""
        persisted = {k: v for k, v in job_state.items() if k != "cached_data"}
        if isinstance(persisted.get("result"), dict):
            persisted["result"] = _strip_bloat_from_result(persisted["result"])
        job_id = str(persisted.get("job_id") or "")
        if not job_id:
            return persisted

        existing_mem = ScreenerService._scan_jobs.get(job_id)
        if isinstance(existing_mem, dict) and persisted.get("status") in ("queued", "running"):
            prev_pct = int(existing_mem.get("progress") or 0)
            new_pct = int(persisted.get("progress") or 0)
            if new_pct < prev_pct:
                persisted["progress"] = prev_pct

        ScreenerService._scan_jobs[job_id] = dict(persisted)
        try:
            await cache_set(f"screener_job:{job_id}", persisted, ttl=ttl)
        except Exception:
            pass
        return persisted

    @staticmethod
    async def _clear_active_sector_pointer(norm_sector: str, job_id: str) -> None:
        if ScreenerService._active_sector_jobs.get(norm_sector) == job_id:
            ScreenerService._active_sector_jobs.pop(norm_sector, None)
        try:
            active_id = await cache_get(f"screener_active_job:{norm_sector}")
            if active_id == job_id:
                await cache_delete(f"screener_active_job:{norm_sector}")
        except Exception:
            pass

    @staticmethod
    async def _execute_claimed_scan_job(
        job_id: str,
        symbols: Optional[list[str]],
        norm_sector: str,
        force_refresh: bool,
        worker_label: str,
        pace_seconds: float = 0.05,
    ) -> dict:
        """Execute a claimed screener job with throttled monotonic Redis progress updates."""
        default_est = 50 if norm_sector in ("ALL_INDIA_HIGH_PROFIT", "ALL_INDIA_STRICT_PRETRIGGER") else (45 if norm_sector == "ALL_LIQUID_INDIA" else len(NIFTY_UNIVERSE))
        total_syms = len(symbols) if symbols else default_est
        started_iso = ScreenerService._now_iso()
        job_state: dict[str, Any] = {
            "job_id": job_id,
            "sector": norm_sector,
            "status": "running",
            "progress": 8,
            "stage": "Initializing scanner",
            "current_symbol": None,
            "completed": 0,
            "total": total_syms,
            "worker": worker_label,
            "started_at": started_iso,
            "updated_at": started_iso,
            "result": None,
            "error": None,
        }
        await ScreenerService._persist_scan_job(job_state)
        try:
            await cache_set("screener:interactive_active", job_id, ttl=90)
        except Exception:
            pass

        last_flush_ts = 0.0
        last_flush_pct = 8
        flush_lock = asyncio.Lock()

        async def _on_progress(
            completed: int,
            total: int,
            stage: Optional[str] = None,
            pct: Optional[int] = None,
            current_symbol: Optional[str] = None,
        ) -> None:
            nonlocal last_flush_ts, last_flush_pct
            computed_pct = pct if pct is not None else min(96, max(18, int((completed / max(1, total)) * 75) + 20))
            now_m = time_mod.monotonic()
            # Keep progress strictly monotonic and throttle Redis writes to <= ~3/sec cleanly
            is_stage_jump = stage is not None and current_symbol is None
            should_flush = (
                is_stage_jump
                or completed >= total
                or (now_m - last_flush_ts) >= 0.35
                or computed_pct >= last_flush_pct + 4
            )
            async with flush_lock:
                if computed_pct < job_state["progress"]:
                    computed_pct = job_state["progress"]
                job_state["completed"] = completed
                job_state["total"] = total
                job_state["progress"] = computed_pct
                if stage:
                    job_state["stage"] = stage
                if current_symbol is not None:
                    job_state["current_symbol"] = current_symbol
                job_state["updated_at"] = ScreenerService._now_iso()
                if not should_flush:
                    return
                last_flush_ts = now_m
                last_flush_pct = computed_pct
                await ScreenerService._persist_scan_job(job_state)

        try:
            res = await ScreenerService.run_screener(
                symbols=symbols,
                sector=norm_sector,
                force_refresh=force_refresh,
                pace_seconds=pace_seconds,
                progress_cb=_on_progress,
            )
            resolved_total = int(res.get("total_scanned") or total_syms) if isinstance(res, dict) else total_syms
            job_state["status"] = "completed"
            job_state["progress"] = 100
            job_state["stage"] = "Completed"
            job_state["current_symbol"] = None
            job_state["completed"] = resolved_total
            job_state["total"] = resolved_total
            job_state["result"] = res
            done_iso = ScreenerService._now_iso()
            job_state["updated_at"] = done_iso
            job_state["finished_at"] = done_iso
            await ScreenerService._persist_scan_job(job_state)
            return res
        except Exception as exc:
            logger.error(f"Scan job {job_id} ({worker_label}) failed: {exc}")
            job_state["status"] = "failed"
            job_state["stage"] = "Scan failed"
            job_state["error"] = str(exc)
            job_state["updated_at"] = ScreenerService._now_iso()
            await ScreenerService._persist_scan_job(job_state)
            raise
        finally:
            if len(ScreenerService._local_claimed_jobs) > 100:
                for old_k in list(ScreenerService._local_claimed_jobs.keys())[:-50]:
                    ScreenerService._local_claimed_jobs.pop(old_k, None)
            await ScreenerService._clear_active_sector_pointer(norm_sector, job_id)
            try:
                active_flag = await cache_get("screener:interactive_active")
                if active_flag == job_id:
                    await cache_delete("screener:interactive_active")
            except Exception:
                pass

    @staticmethod
    def _compute_symbol_scoring_sync(
        candles: list[dict],
        symbol: str,
        prefetched_nifty_indicators: Optional[dict] = None,
        nifty_candles: Optional[list[dict]] = None,
        fundamentals: Optional[dict] = None,
        market_cap: float = 0.0,
    ) -> tuple[dict, list[dict], dict]:
        """
        Runs technical indicator calculation, relative strength enrichment,
        signal evaluation, and PyTorch/LightGBM ensemble scoring in a single
        bounded ML executor dispatch — preventing event-loop freezing.
        """
        indicators = indicator_service.compute_all(candles) if len(candles) >= 30 else {}
        if indicators:
            try:
                nifty_ind = prefetched_nifty_indicators
                if not nifty_ind and nifty_candles and len(nifty_candles) >= 20:
                    nifty_ind = indicator_service.compute_all(nifty_candles)
                if nifty_ind and len(nifty_ind) > 0 and "price_return_20d" in nifty_ind:
                    indicators["rs_momentum_20d"] = (
                        indicators.get("price_return_20d", 0.0) - nifty_ind.get("price_return_20d", 0.0)
                    )
            except Exception as ex:
                logger.warning(f"Failed to compute RS momentum for {symbol}: {ex}")

        signals = signal_engine.evaluate(indicators, symbol)
        ai_res = ai_engine_service.score(
            indicators if indicators else {},
            symbol=symbol,
            market_cap=market_cap,
            compute_shap=False,
            candles=candles if isinstance(candles, list) else None,
            fundamentals=fundamentals,
        )
        return indicators, signals, ai_res

    @staticmethod
    async def start_scan_job(sector: str = None, force_refresh: bool = True) -> dict:
        """
        Non-blocking async scan launcher: returns immediately with an active job_id
        (coalescing only genuinely active, non-stale jobs via Redis) and Last-Known-Good
        snapshot so the browser never waits on stalled Celery queues or 60s proxies.
        """
        norm_sector = sector.upper().replace(" ", "_") if sector else "DEFAULT"
        is_full_market_funnel = norm_sector in ("ALL_LIQUID_INDIA", "ALL_INDIA_HIGH_PROFIT", "ALL_INDIA_STRICT_PRETRIGGER")
        symbols = None if is_full_market_funnel else SECTOR_UNIVERSES.get(norm_sector, NIFTY_UNIVERSE)
        est_total = 50 if norm_sector in ("ALL_INDIA_HIGH_PROFIT", "ALL_INDIA_STRICT_PRETRIGGER") else (45 if is_full_market_funnel else len(symbols or []))

        # Fast-path: if fresh cache already exists and caller did not ask to force refresh, return immediately
        if not force_refresh:
            try:
                fresh = await cache_get(f"screener_results_{norm_sector}")
                if isinstance(fresh, dict) and "buy_stocks" in fresh:
                    cached_total = int(fresh.get("total_scanned") or est_total)
                    return {
                        "job_id": f"cached_{norm_sector}",
                        "sector": norm_sector,
                        "status": "completed",
                        "progress": 100,
                        "stage": "Loaded cached results",
                        "completed": cached_total,
                        "total": cached_total,
                        "result": fresh,
                        "error": None,
                    }
            except Exception:
                pass

        # Coalesce with an actively progressing job (check Redis first across processes!)
        candidate_ids: list[str] = []
        try:
            redis_active_id = await cache_get(f"screener_active_job:{norm_sector}")
            if isinstance(redis_active_id, str) and redis_active_id:
                candidate_ids.append(redis_active_id)
        except Exception:
            pass
        mem_active_id = ScreenerService._active_sector_jobs.get(norm_sector)
        if mem_active_id and mem_active_id not in candidate_ids:
            candidate_ids.append(mem_active_id)

        for existing_job_id in candidate_ids:
            live_job = None
            try:
                live_job = await cache_get(f"screener_job:{existing_job_id}")
            except Exception:
                live_job = None
            if not isinstance(live_job, dict):
                mem_job = ScreenerService._scan_jobs.get(existing_job_id)
                # Never reuse an in-memory Celery-dispatched stub if Redis lost it
                if isinstance(mem_job, dict) and not mem_job.get("celery_task_id"):
                    live_job = mem_job

            if isinstance(live_job, dict) and live_job.get("status") in ("queued", "running"):
                if not ScreenerService._is_job_stale(live_job, stale_after_seconds=ScreenerService._ACTIVE_JOB_STALE_SECONDS):
                    resp = dict(live_job)
                    resp.pop("cached_data", None)
                    return resp

            # Retiring stale / completed / orphaned pointer
            await ScreenerService._clear_active_sector_pointer(norm_sector, existing_job_id)

        # Grab quick LKG or fresh cache so UI can render without blank wait
        quick_data = None
        try:
            quick_data = await cache_get(f"screener_results_{norm_sector}")
            if not (isinstance(quick_data, dict) and "buy_stocks" in quick_data):
                quick_data = await cache_get(f"screener_lkg_{norm_sector}")
        except Exception:
            quick_data = None

        job_id = f"scan_{norm_sector}_{uuid.uuid4().hex[:10]}"
        now_iso = ScreenerService._now_iso()
        job_state = {
            "job_id": job_id,
            "sector": norm_sector,
            "status": "running",
            "progress": 5,
            "stage": "Queued for market scan",
            "current_symbol": None,
            "completed": 0,
            "total": est_total,
            "worker": None,
            "started_at": now_iso,
            "updated_at": now_iso,
            "cached_data": quick_data if isinstance(quick_data, dict) and "buy_stocks" in quick_data else None,
            "result": None,
            "error": None,
        }
        ScreenerService._scan_jobs[job_id] = {k: v for k, v in job_state.items() if k != "cached_data"}
        ScreenerService._active_sector_jobs[norm_sector] = job_id

        # Keep bounded in-memory job history (also prune stale Celery stubs older than 5m)
        if len(ScreenerService._scan_jobs) > 50:
            oldest = list(ScreenerService._scan_jobs.keys())[:-25]
            for old_id in oldest:
                old_job = ScreenerService._scan_jobs.get(old_id)
                if not old_job or old_job.get("status") != "running" or ScreenerService._is_job_stale(old_job, 180.0):
                    ScreenerService._scan_jobs.pop(old_id, None)

        try:
            await cache_set(f"screener_active_job:{norm_sector}", job_id, ttl=240)
            await cache_set("screener:interactive_active", job_id, ttl=90)
        except Exception:
            pass

        # 1. Forward scan to dedicated Celery worker at highest priority (0)
        dispatched_to_celery = False
        if not os.getenv("PYTEST_CURRENT_TEST") and os.getenv("ENABLE_CELERY_SCREENER", "true").lower() == "true":
            try:
                from backend.tasks.market_tasks import run_sector_screener_task
                celery_res = run_sector_screener_task.apply_async(
                    kwargs={"sector": norm_sector, "force_refresh": force_refresh, "job_id": job_id},
                    priority=0,
                    retry=False,
                )
                if celery_res and celery_res.id:
                    dispatched_to_celery = True
                    job_state["status"] = "queued"
                    job_state["stage"] = "Queued for high-priority worker"
                    job_state["celery_task_id"] = str(celery_res.id)
                    await ScreenerService._persist_scan_job(job_state, ttl=900)
                    logger.info(f"Dispatched sector screener for {norm_sector} to Celery worker (task_id: {celery_res.id})")

                    # Hybrid rescue watchdog: if Celery hasn't claimed within ~4.5s (e.g. busy EOD/bulk tasks),
                    # Uvicorn atomically claims ownership and runs the scan asynchronously so UI never hangs at 5%.
                    async def _celery_pickup_watchdog() -> None:
                        await asyncio.sleep(ScreenerService._WATCHDOG_DELAY_SECONDS)
                        try:
                            cur = await cache_get(f"screener_job:{job_id}")
                            if isinstance(cur, dict) and (
                                cur.get("status") in ("completed", "failed")
                                or cur.get("worker") is not None
                                or int(cur.get("progress") or 0) > 6
                            ):
                                return
                        except Exception:
                            return

                        if await ScreenerService._claim_scan_job(job_id, "api-watchdog"):
                            logger.warning(
                                f"Celery did not start {job_id} ({norm_sector}) within {ScreenerService._WATCHDOG_DELAY_SECONDS}s; "
                                "activating API async rescue worker."
                            )
                            try:
                                await ScreenerService._execute_claimed_scan_job(
                                    job_id=job_id,
                                    symbols=symbols,
                                    norm_sector=norm_sector,
                                    force_refresh=force_refresh,
                                    worker_label="api-watchdog",
                                    pace_seconds=0.05,
                                )
                            except Exception:
                                pass

                    w_task = asyncio.create_task(_celery_pickup_watchdog())
                    ScreenerService._scan_bg_tasks.add(w_task)
                    w_task.add_done_callback(ScreenerService._scan_bg_tasks.discard)
            except Exception as e:
                logger.debug(f"Celery dispatch unavailable, using bounded async fallback: {e}")
                dispatched_to_celery = False

        # 2. Resilient fallback for standalone unit testing or environments without Celery
        if not dispatched_to_celery:
            async def _run_job() -> None:
                if not await ScreenerService._claim_scan_job(job_id, "api-async"):
                    return
                try:
                    await ScreenerService._execute_claimed_scan_job(
                        job_id=job_id,
                        symbols=symbols,
                        norm_sector=norm_sector,
                        force_refresh=force_refresh,
                        worker_label="api-async",
                        pace_seconds=0.05,
                    )
                except Exception:
                    pass

            task = asyncio.create_task(_run_job())
            ScreenerService._scan_bg_tasks.add(task)
            task.add_done_callback(ScreenerService._scan_bg_tasks.discard)

        return dict(job_state)

    @staticmethod
    async def get_scan_job_status(job_id: str) -> Optional[dict]:
        """Return lightweight status of an async screener scan job and fail stale jobs cleanly."""
        # Check Redis first (updated cleanly by Celery or API watchdog)
        try:
            cached = await cache_get(f"screener_job:{job_id}")
            if isinstance(cached, dict):
                cleaned = {k: v for k, v in cached.items() if k != "cached_data"}
                if cleaned.get("status") in ("queued", "running") and ScreenerService._is_job_stale(
                    cleaned, stale_after_seconds=ScreenerService._POLL_JOB_STALE_SECONDS
                ):
                    cleaned["status"] = "failed"
                    cleaned["stage"] = "Worker timeout"
                    cleaned["error"] = "Background scan stalled without progress updates. Please click Run Scan to retry."
                    cleaned["updated_at"] = ScreenerService._now_iso()
                    await ScreenerService._persist_scan_job(cleaned, ttl=300)
                    norm_sec = str(cleaned.get("sector") or "")
                    if norm_sec:
                        await ScreenerService._clear_active_sector_pointer(norm_sec, job_id)
                return cleaned
        except Exception:
            pass

        # Fallback to in-process job dict ONLY if not orphaned after Celery Redis expiration
        job = ScreenerService._scan_jobs.get(job_id)
        if job:
            cleaned = {k: v for k, v in job.items() if k != "cached_data"}
            if cleaned.get("celery_task_id") and cleaned.get("status") in ("queued", "running"):
                if ScreenerService._is_job_stale(cleaned, stale_after_seconds=12.0):
                    cleaned["status"] = "failed"
                    cleaned["stage"] = "Worker unavailable"
                    cleaned["error"] = "Scan job state expired or worker restarted. Please retry."
                    ScreenerService._scan_jobs[job_id] = cleaned
                    norm_sec = str(cleaned.get("sector") or "")
                    if norm_sec:
                        await ScreenerService._clear_active_sector_pointer(norm_sec, job_id)
            elif cleaned.get("status") in ("queued", "running") and ScreenerService._is_job_stale(
                cleaned, stale_after_seconds=ScreenerService._POLL_JOB_STALE_SECONDS
            ):
                cleaned["status"] = "failed"
                cleaned["stage"] = "Scan timeout"
                cleaned["error"] = "Background scan timed out. Please retry."
                ScreenerService._scan_jobs[job_id] = cleaned
            return cleaned
        return None

    @staticmethod
    async def run_screener(
        symbols: list[str] = None,
        sector: str = None,
        force_refresh: bool = False,
        pace_seconds: float = 0.05,
        progress_cb: Optional[Callable[..., Any]] = None,
    ) -> dict:
        """
        Run the multi-factor screener on a list of symbols or sector universe.
        Uses Single-Flight coalescing (even on force_refresh=True), bounded semaphore
        pacing, per-symbol watchdog timeouts, and ML-executor isolation so upstream
        rate limits & event loop never choke.
        """
        norm_sector = sector.upper().replace(" ", "_") if sector else "DEFAULT"
        user_passed_symbols = bool(symbols)
        is_high_profit_sector = norm_sector in ("ALL_INDIA_HIGH_PROFIT", "ALL_INDIA_STRICT_PRETRIGGER")
        is_full_market_funnel = norm_sector in ("ALL_LIQUID_INDIA", "ALL_INDIA_HIGH_PROFIT", "ALL_INDIA_STRICT_PRETRIGGER") and not user_passed_symbols
        if not symbols:
            if norm_sector in ("ALL_LIQUID_INDIA", "ALL_INDIA_HIGH_PROFIT", "ALL_INDIA_STRICT_PRETRIGGER"):
                # Keep initial placeholder estimate compact while Stage 1-2 funnel shortlists top candidates
                symbols = []
            else:
                symbols = SECTOR_UNIVERSES.get(norm_sector, NIFTY_UNIVERSE)

        cb_accepts_rich = False
        if progress_cb is not None:
            try:
                sig = inspect.signature(progress_cb)
                cb_accepts_rich = "stage" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                )
            except Exception:
                cb_accepts_rich = False

        async def _notify_progress(
            completed: int,
            total: int,
            stage: Optional[str] = None,
            pct: Optional[int] = None,
            current_symbol: Optional[str] = None,
        ) -> None:
            if not progress_cb:
                return
            try:
                if cb_accepts_rich:
                    ret = progress_cb(completed, total, stage=stage, pct=pct, current_symbol=current_symbol)
                else:
                    ret = progress_cb(completed, total)
                if inspect.isawaitable(ret):
                    await ret
            except Exception:
                pass

        cache_key = f"screener_results_{norm_sector}"
        lkg_key = f"screener_lkg_{norm_sector}"
        if not force_refresh:
            cached = await cache_get(cache_key)
            if cached and isinstance(cached, dict) and "buy_stocks" in cached:
                logger.info(f"Returning cached screener results for {norm_sector}")
                await _notify_progress(len(symbols), len(symbols), stage="Loaded cached results", pct=100)
                return cached

        sf_key = f"sf:screener:run:{norm_sector}:{len(symbols)}:{bool(force_refresh)}"

        async def _execute_scan() -> dict:
            if not force_refresh:
                cached_inner = await cache_get(cache_key)
                if cached_inner and isinstance(cached_inner, dict) and "buy_stocks" in cached_inner:
                    await _notify_progress(len(symbols), len(symbols), stage="Loaded cached results", pct=100)
                    return cached_inner

            prefetched_candles_map: dict[str, list[dict]] = {}
            delivery_meta_map: dict[str, dict] = {}
            funnel_meta_out: dict[str, Any] = {}
            target_symbols = list(symbols)
            is_sector_funnel = (not user_passed_symbols) and (norm_sector in SECTOR_UNIVERSES) and (norm_sector != "NIFTY_50")

            if is_full_market_funnel:
                funnel_cap = 50 if is_high_profit_sector else 45
                stage_label = (
                    "Screening NSE+BSE Strict Pre-Trigger Best-Entry Funnel"
                    if norm_sector == "ALL_INDIA_STRICT_PRETRIGGER"
                    else (
                        "Screening NSE+BSE Best-Entry & High-Profit Funnel"
                        if is_high_profit_sector
                        else "Running Stage 1-2 NSE+BSE Bhavcopy funnel"
                    )
                )
                await _notify_progress(0, funnel_cap, stage=stage_label, pct=8)
                try:
                    from backend.data.ingestion.bhavcopy_service import bhavcopy_service
                    funnel_mode = "HIGH_PROFIT_NEAR_BEST_BUY" if is_high_profit_sector else "LIQUID_MOMENTUM"
                    shortlisted, prefetched_candles_map = await asyncio.wait_for(
                        bhavcopy_service.run_local_vectorized_funnel(
                            limit=funnel_cap,
                            mode=funnel_mode,
                            meta_out=funnel_meta_out,
                        ),
                        timeout=10.0,
                    )
                    if len(shortlisted) >= 10:
                        target_symbols = [item["symbol"] for item in shortlisted]
                        delivery_meta_map = {item["symbol"]: item for item in shortlisted}
                    else:
                        target_symbols = ScreenerService.get_all_sector_symbols()[:funnel_cap]
                except Exception as funnel_err:
                    logger.debug(f"Bhavcopy local funnel unavailable ({funnel_err}); falling back to multi-sector universe.")
                    target_symbols = ScreenerService.get_all_sector_symbols()[:funnel_cap]
            elif is_sector_funnel:
                sector_cap = 30
                await _notify_progress(0, sector_cap, stage=f"Running full-sector Bhavcopy funnel ({norm_sector})", pct=8)
                try:
                    from backend.data.ingestion.bhavcopy_service import bhavcopy_service
                    shortlisted, prefetched_candles_map = await asyncio.wait_for(
                        bhavcopy_service.run_local_vectorized_funnel(
                            limit=sector_cap,
                            min_price=20.0,
                            min_turnover_cr=1.0 if norm_sector == "MICRO_CAP" else 2.0,
                            mode="HIGH_PROFIT_NEAR_BEST_BUY",
                            sector_filter=norm_sector,
                            seed_symbols=list(symbols),
                            meta_out=funnel_meta_out,
                        ),
                        timeout=8.0,
                    )
                    if len(shortlisted) >= 5:
                        target_symbols = [item["symbol"] for item in shortlisted]
                        delivery_meta_map = {item["symbol"]: item for item in shortlisted}
                    else:
                        target_symbols = list(symbols)[:sector_cap]
                        prefetched_candles_map = await asyncio.wait_for(
                            bhavcopy_service.prefetch_local_daily_candles(target_symbols, min_bars=120, max_stale_days=5),
                            timeout=3.0,
                        )
                except Exception as sec_funnel_err:
                    logger.debug(f"Sector Bhavcopy funnel unavailable for {norm_sector} ({sec_funnel_err}); using expanded canonical roster.")
                    target_symbols = list(symbols)[:sector_cap]
            elif target_symbols:
                try:
                    from backend.data.ingestion.bhavcopy_service import bhavcopy_service
                    prefetched_candles_map = await asyncio.wait_for(
                        bhavcopy_service.prefetch_local_daily_candles(target_symbols, min_bars=120, max_stale_days=5),
                        timeout=3.0,
                    )
                except Exception as db_pref_err:
                    logger.debug(f"Sector DB candle prefetch skipped ({db_pref_err})")

            logger.info(f"Starting Swing Trade Screener for {len(target_symbols)} symbols ({norm_sector})...")
            await _notify_progress(0, len(target_symbols), stage="Fetching live bulk quotes", pct=10)

            # 1. Pre-fetch real-time quotes in bulk (1 single Fyers API call instead of N separate calls) + India VIX
            quotes_map = {}
            try:
                bulk_req = list(dict.fromkeys([*target_symbols, "^INDIAVIX"]))
                quotes_map = await asyncio.wait_for(market_data_service.fetch_quotes_bulk(bulk_req), timeout=8.0)
            except Exception as e:
                logger.debug(f"Failed to prefetch bulk quotes for {norm_sector}: {e}")
            vix_quote = quotes_map.pop("^INDIAVIX", None) if isinstance(quotes_map, dict) else None

            await _notify_progress(0, len(target_symbols), stage="Evaluating Nifty 50 regime", pct=16)

            # 2. Pre-fetch benchmark Nifty 50 + India VIX candles ONCE (limit=120 -> converged EMA-50 in 1 chunk)
            nifty_indicators = {}
            vix_candles = []
            try:
                n_res, v_res = await asyncio.gather(
                    asyncio.wait_for(market_data_service.fetch_candles("^NSEI", "1d", limit=120), timeout=8.0),
                    asyncio.wait_for(market_data_service.fetch_candles("^INDIAVIX", "1d", limit=30), timeout=5.0),
                    return_exceptions=True,
                )
                nifty_candles = n_res if isinstance(n_res, list) else []
                vix_candles = v_res if isinstance(v_res, list) else []
                if len(nifty_candles) >= 20:
                    nifty_indicators = await run_in_ml_executor(indicator_service.compute_all, nifty_candles)
            except Exception as e:
                logger.debug(f"Failed to prefetch Nifty/VIX regime data: {e}")

            # Phase 1: Compute multi-factor VIX, global macro FX/yield overlay, cached 11-sector RRG & batch DB delivery Z-scores
            from backend.services.regime_engine import (
                analyze_multi_factor_vix,
                assess_global_macro_overlay,
                compute_distribution_days,
            )
            vix_multi = analyze_multi_factor_vix(vix_candles, spot_vix=(vix_quote or {}).get("price"))
            dist_days_25d = compute_distribution_days(nifty_candles if "nifty_candles" in locals() else None)
            sector_rrg_map: dict[str, dict] = {}
            global_macro_map: dict = {}
            delivery_z_map: dict[str, dict] = {}
            try:
                rrg_payload, gm_res = await asyncio.gather(
                    cache_get("market:sectors:rrg:v1"),
                    asyncio.wait_for(assess_global_macro_overlay(), timeout=1.5),
                    return_exceptions=True,
                )
                if isinstance(rrg_payload, dict) and rrg_payload.get("sectors"):
                    sector_rrg_map = {
                        r["symbol"]: r for r in rrg_payload["sectors"] if isinstance(r, dict) and r.get("symbol")
                    }
                if isinstance(gm_res, dict):
                    global_macro_map = gm_res
            except Exception:
                pass
            if not os.getenv("PYTEST_CURRENT_TEST"):
                try:
                    from backend.core.database import AsyncSessionLocal
                    from backend.data.ingestion.bhavcopy_service import bhavcopy_service as _bh_svc
                    async with AsyncSessionLocal() as _deliv_db:
                        delivery_z_map = await asyncio.wait_for(
                            _bh_svc.get_delivery_zscore_map(_deliv_db, target_symbols),
                            timeout=2.0,
                        )
                except Exception:
                    delivery_z_map = {}

            from backend.services.market_funnel import assess_macro_stress_regime as _assess_macro_pre
            n_pre_close = float(nifty_indicators.get("close") or 0.0) if isinstance(nifty_indicators, dict) else 0.0
            n_pre_e20 = float(nifty_indicators.get("ema_21") or nifty_indicators.get("ema_20") or 0.0) if isinstance(nifty_indicators, dict) else 0.0
            n_pre_e50 = float(nifty_indicators.get("ema_50") or 0.0) if isinstance(nifty_indicators, dict) else 0.0
            n_pre_adx = float(nifty_indicators.get("adx_14") or 22.0) if isinstance(nifty_indicators, dict) else 22.0
            macro_pre = _assess_macro_pre(
                nifty_close=n_pre_close,
                nifty_ema20=n_pre_e20,
                nifty_ema50=n_pre_e50,
                vix_level=vix_multi["vix_level"],
                vix_3d_change_pct=vix_multi["vix_3d_change_pct"],
                distribution_days_25d=dist_days_25d,
                nifty_adx=n_pre_adx,
                benchmark_bars=nifty_candles if "nifty_candles" in locals() else None,
            )

            await _notify_progress(0, len(target_symbols), stage=f"Scanning {len(target_symbols)} symbols", pct=20)

            # 3. Paced bounded concurrency (4 workers + higher per-symbol budget for sector scans prevents timeouts)
            sem = asyncio.Semaphore(4)
            completed_count = 0
            symbol_timeout = 30.0 if len(target_symbols) <= 30 else 20.0

            async def _run_one(idx: int, sym: str):
                nonlocal completed_count
                async with sem:
                    if idx > 0 and pace_seconds > 0:
                        # Gentle stagger keeps Fyers/Yahoo/Screener within safe burst envelope
                        await asyncio.sleep(min(0.25, pace_seconds))
                    try:
                        q_payload = quotes_map.get(sym)
                        d_row = {**(delivery_meta_map.get(sym) or {}), **(delivery_z_map.get(sym) or {})}
                        if d_row:
                            q_payload = {
                                **(q_payload or {}),
                                "delivery_pct": d_row.get("delivery_pct") if d_row.get("delivery_pct") is not None else (q_payload or {}).get("delivery_pct"),
                                "avg_turnover_cr": d_row.get("avg_turnover_cr") if d_row.get("avg_turnover_cr") is not None else (q_payload or {}).get("avg_turnover_cr"),
                            }
                        nifty_with_ctx = (
                            {
                                **(nifty_indicators or {}),
                                "_phase1_ctx": {
                                    "regime_info": macro_pre,
                                    "sector_rrg": sector_rrg_map,
                                    "global_macro": global_macro_map,
                                    "delivery_meta": d_row,
                                },
                            }
                            if (sector_rrg_map or global_macro_map or d_row or macro_pre)
                            else nifty_indicators
                        )
                        res = await asyncio.wait_for(
                            ScreenerService._analyze_symbol(
                                sym,
                                force_refresh=force_refresh,
                                prefetched_quote=q_payload,
                                prefetched_nifty_indicators=nifty_with_ctx,
                                prefetched_candles=prefetched_candles_map.get(sym),
                            ),
                            timeout=symbol_timeout,
                        )
                        if isinstance(res, dict) and sym in delivery_meta_map:
                            res["delivery_pct"] = delivery_meta_map[sym].get("delivery_pct")
                            res["avg_turnover_cr"] = delivery_meta_map[sym].get("avg_turnover_cr")
                        return res
                    except asyncio.TimeoutError:
                        logger.warning(f"Screener symbol watchdog timeout ({symbol_timeout:.0f}s) for {sym}; skipping cleanly.")
                        return {"symbol": sym, "error": "Symbol timeout"}
                    finally:
                        completed_count += 1
                        clean_sym = sym.replace(".NS", "").replace(".BO", "")
                        pct_now = min(95, max(20, int((completed_count / max(1, len(target_symbols))) * 75) + 20))
                        await _notify_progress(
                            completed_count,
                            len(target_symbols),
                            stage=f"Scanning {clean_sym} ({completed_count}/{len(target_symbols)})",
                            pct=pct_now,
                            current_symbol=clean_sym,
                        )

            results = await asyncio.gather(
                *[_run_one(i, sym) for i, sym in enumerate(target_symbols)],
                return_exceptions=True,
            )
            await _notify_progress(len(target_symbols), len(target_symbols), stage="Ranking BUY/SELL/HOLD setups", pct=97)

            all_results = []
            for res in results:
                if isinstance(res, dict) and res.get("total_score", 0) > 0 and not res.get("error"):
                    all_results.append(res)

            # Categorize into explicit trading lists
            from backend.services.market_funnel import (
                FunnelTracker,
                assess_macro_stress_regime,
                classify_best_buy_eligibility,
            )

            tracker = FunnelTracker()
            tracker.record("universe_scanned", len(target_symbols))
            tracker.record("valid_enriched", len(all_results))

            n_close = float(nifty_indicators.get("close") or 0.0) if isinstance(nifty_indicators, dict) else 0.0
            n_ema20 = float(nifty_indicators.get("ema_21") or nifty_indicators.get("ema_20") or 0.0) if isinstance(nifty_indicators, dict) else 0.0
            n_ema50 = float(nifty_indicators.get("ema_50") or 0.0) if isinstance(nifty_indicators, dict) else 0.0
            n_vix = float(
                (vix_quote or {}).get("price")
                or (vix_candles[-1].get("close") if vix_candles and isinstance(vix_candles[-1], dict) else 0.0)
                or 15.0
            )
            above_50_cnt = sum(
                1 for r in all_results
                if float((r.get("indicators") or {}).get("ema_50") or 0.0) > 0
                and float((r.get("trade_plan") or {}).get("current_price") or 0.0) > float((r.get("indicators") or {}).get("ema_50") or 0.0)
            )
            with_ema50_cnt = sum(1 for r in all_results if float((r.get("indicators") or {}).get("ema_50") or 0.0) > 0)
            breadth_pct = (above_50_cnt / with_ema50_cnt * 100.0) if with_ema50_cnt >= 5 else None
            macro_info = assess_macro_stress_regime(
                nifty_close=n_close,
                nifty_ema20=n_ema20,
                nifty_ema50=n_ema50,
                vix_level=n_vix,
                breadth_above_ema50_pct=breadth_pct,
                vix_3d_change_pct=vix_multi["vix_3d_change_pct"],
                distribution_days_25d=dist_days_25d,
                nifty_adx=n_pre_adx,
                benchmark_bars=nifty_candles if "nifty_candles" in locals() else None,
            )
            tracker.macro_regime = macro_info

            for r in all_results:
                cs = str(r.get("cap_segment") or "SMALL_CAP").upper()
                if cs in tracker.cap_counts:
                    tracker.cap_counts[cs] += 1

            buy_stocks = [r for r in all_results if r.get("action") == "BUY"]
            sell_stocks = [r for r in all_results if r.get("action") == "SELL"]
            hold_stocks = [r for r in all_results if r.get("action") == "HOLD"]
            tracker.record("raw_buy_signals", len(buy_stocks))

            def _classify_veto_bucket(item: dict) -> str:
                tp = item.get("trade_plan") or {}
                reason_txt = str(
                    item.get("buy_veto_reason")
                    or tp.get("best_buy_eligibility_reason")
                    or tp.get("entry_advice")
                    or ""
                ).lower()
                if not reason_txt or "range-bound" in reason_txt or "consolidation" in reason_txt:
                    return "LOW_CONVICTION"
                if any(k in reason_txt for k in ("crash", "chop_range", "bear_distribution", "macro")):
                    return "CHOP_MACRO"
                if "sector index gate" in reason_txt or "rrg" in reason_txt or "lagging" in reason_txt:
                    return "SECTOR_RRG"
                if "chartist" in reason_txt or "bearish pattern" in reason_txt or "resistance ceiling" in reason_txt:
                    return "CHARTIST"
                if any(k in reason_txt for k in ("over-extended", "exhaustion", "rsi ", "falling-knife", "intraday selloff")):
                    return "OVERBOUGHT_EXTENDED"
                if any(k in reason_txt for k in ("no-chase", "already ran", "payoff", "trigger", "low_payoff")):
                    return "NO_CHASE"
                if any(k in reason_txt for k in ("expectancy", "win prob", "r:r", "risk-reward", "physics")):
                    return "EV_WINPROB_RR"
                if any(k in reason_txt for k in ("200-ema", "50-ema", "ema cross", "downtrend", "adx", "ml ensemble")):
                    return "TREND_EMA"
                if "earnings" in reason_txt or "blackout" in reason_txt:
                    return "EARNINGS_BLACKOUT"
                if any(k in reason_txt for k in ("advisory", "ca/security", "forensic", "surveillance", "t2t")):
                    return "FUNDAMENTAL_ADVISORY"
                if any(k in reason_txt for k in ("data integrity", "spike", "liquidity", "circuit-lock")):
                    return "DATA_HYGIENE"
                return "LOW_CONVICTION"

            def _buy_profit_quality_key(item: dict) -> tuple:
                tp = item.get("trade_plan") or {}
                ev_p = float(tp.get("expected_value_pct") or item.get("expected_value_pct") or 0.0)
                win_p = float(tp.get("calibrated_win_prob") or item.get("calibrated_win_prob") or 0.0)
                rr_p = float(tp.get("reward_to_risk") or 0.0)
                hp_score = float(item.get("high_profit_rank_score") or item.get("total_score") or 0.0)
                ch_delta = float((item.get("chartist") or {}).get("chartist_score_delta") or 0.0)
                tot_sc = float(item.get("total_score") or 0.0)
                composite = (
                    (ev_p * 4.0)
                    + (win_p * 30.0)
                    + (hp_score * 0.35)
                    + (ch_delta * 1.5)
                    + (rr_p * 2.5)
                    + (tot_sc * 0.25)
                )
                return (
                    bool(item.get("is_below_best_buy")) if is_high_profit_sector else False,
                    bool(tp.get("best_buy_eligible")) if is_high_profit_sector else False,
                    (str(tp.get("best_buy_eligibility_mode") or "") == "BREAKOUT_TRIGGER") if is_high_profit_sector else False,
                    composite,
                )

            veto_breakdown: dict[str, int] = {}
            for h_item in hold_stocks:
                bucket = _classify_veto_bucket(h_item)
                veto_breakdown[bucket] = veto_breakdown.get(bucket, 0) + 1

            raw_buy_candidates = 0
            if is_high_profit_sector:
                strict_pretrigger_mode = (norm_sector == "ALL_INDIA_STRICT_PRETRIGGER")

                # Reject broken trades below Stop Loss; in STRICT_PRETRIGGER also strictly filter out chased/low-payoff picks
                def _is_healthy_best_buy_setup(item: dict) -> bool:
                    tp = item.get("trade_plan") or {}
                    cmp_p = float(tp.get("current_price") or item.get("current_price") or 0.0)
                    sl_p = float(tp.get("stop_loss") or 0.0)
                    bb_p = float(tp.get("best_buy_price") or 0.0)
                    tgt_p = float(tp.get("target_price") or 0.0)
                    ev_p = float(tp.get("expected_value_pct") or 0.0)
                    if cmp_p > 0 and sl_p > 0 and cmp_p <= sl_p:
                        return False
                    if item.get("action") == "BUY" and cmp_p > 0 and bb_p > 0 and tgt_p > 0 and sl_p > 0:
                        decision = classify_best_buy_eligibility(
                            current_price=cmp_p,
                            best_buy_price=bb_p,
                            target_price=tgt_p,
                            stop_loss=sl_p,
                            entry_type=str(tp.get("entry_type") or ""),
                            expected_value_pct=ev_p,
                            min_breakout_upside_pct=12.0 if strict_pretrigger_mode else 10.0,
                            min_discount_upside_pct=9.0 if strict_pretrigger_mode else 8.0,
                            strict_no_chase=True,
                        )
                        tp["best_buy_eligibility_mode"] = decision.mode
                        tp["best_buy_eligible"] = decision.eligible
                        tp["best_buy_eligibility_reason"] = decision.reason
                        if strict_pretrigger_mode and not decision.eligible:
                            return False
                    return True

                if macro_info.get("crash_lock_active"):
                    buy_stocks = []
                    veto_breakdown["CHOP_MACRO"] = veto_breakdown.get("CHOP_MACRO", 0) + len(all_results)
                    tracker.zero_stock_reason = macro_info.get("zero_stock_reason")
                else:
                    buy_stocks = [r for r in buy_stocks if _is_healthy_best_buy_setup(r)]
                    if not buy_stocks:
                        tracker.zero_stock_reason = (
                            "Zero BUY picks qualified strict Pre-Trigger Best Buy & Risk-Reward constraints today; cash preserved."
                        )

                raw_buy_candidates = len(buy_stocks)
                tracker.record("strict_pretrigger_final", raw_buy_candidates)
                buy_stocks.sort(key=_buy_profit_quality_key, reverse=True)
                buy_stocks = buy_stocks[:MAX_BUY_SHORTLIST]
                tracker.record("top5_buy_shortlist", len(buy_stocks))
                hold_stocks.sort(key=lambda x: float(x.get("high_profit_rank_score") or x.get("total_score") or 0.0), reverse=True)
                sell_stocks.sort(key=lambda x: x.get("total_score", 0))
                all_results = sorted(
                    [r for r in all_results if _is_healthy_best_buy_setup(r)],
                    key=lambda x: (
                        x.get("action") == "BUY",
                        bool(x.get("is_below_best_buy")),
                        float(x.get("high_profit_rank_score") or x.get("total_score") or 0.0),
                    ),
                    reverse=True,
                )[:50]
                top_setups = [r for r in buy_stocks if float(r.get("total_score", 0) or 0) >= 65] or [r for r in all_results if float(r.get("total_score", 0) or 0) >= 65][:MAX_BUY_SHORTLIST]
            else:
                if macro_info.get("crash_lock_active"):
                    buy_stocks = []
                    veto_breakdown["CHOP_MACRO"] = veto_breakdown.get("CHOP_MACRO", 0) + len(all_results)
                    tracker.zero_stock_reason = macro_info.get("zero_stock_reason")
                else:
                    buy_stocks.sort(key=_buy_profit_quality_key, reverse=True)
                    if not buy_stocks:
                        tracker.zero_stock_reason = (
                            "Zero BUY picks qualified strict Profit-First (Win Prob >= 54%, EV >= +2.5%, R:R >= 2.2, No-Chase) constraints today; capital preserved."
                        )
                raw_buy_candidates = len(buy_stocks)
                tracker.record("strict_pretrigger_final", raw_buy_candidates)
                buy_stocks = buy_stocks[:MAX_BUY_SHORTLIST]
                tracker.record("top5_buy_shortlist", len(buy_stocks))
                sell_stocks.sort(key=lambda x: x.get("total_score", 0))
                hold_stocks.sort(key=lambda x: x.get("total_score", 0), reverse=True)
                all_results.sort(key=lambda x: (x.get("action") == "BUY", float(x.get("total_score", 0) or 0)), reverse=True)
                top_setups = [r for r in buy_stocks if float(r.get("total_score", 0) or 0) >= 65]

            buy_gains = [r["trade_plan"]["expected_gain_pct"] for r in buy_stocks if r.get("trade_plan") and r["trade_plan"].get("expected_gain_pct")]
            buy_rrs = [r["trade_plan"]["reward_to_risk"] for r in buy_stocks if r.get("trade_plan") and r["trade_plan"].get("reward_to_risk")]
            sell_drops = [r["trade_plan"]["expected_gain_pct"] for r in sell_stocks if r.get("trade_plan") and r["trade_plan"].get("expected_gain_pct")]
            below_best_buy_count = sum(1 for r in all_results if r.get("is_below_best_buy"))
            funnel_meta = tracker.to_summary()
            sector_universe_total = int(funnel_meta_out.get("sector_universe_total") or max(len(symbols or []), len(target_symbols)))

            summary = {
                "total_scanned": len(target_symbols),
                "sector_universe_total": sector_universe_total,
                "stage2_shortlisted": len(target_symbols),
                "raw_buy_candidates": raw_buy_candidates,
                "buy_shortlist_cap": MAX_BUY_SHORTLIST,
                "valid_results": len(all_results),
                "buy_count": len(buy_stocks),
                "sell_count": len(sell_stocks),
                "hold_count": len(hold_stocks),
                "below_best_buy_count": below_best_buy_count,
                "rank_mode": "HIGH_PROFIT_NEAR_BEST_BUY" if is_high_profit_sector else "STANDARD_CONVICTION",
                "avg_buy_gain_pct": round(float(np.mean(buy_gains)), 2) if buy_gains else 0.0,
                "avg_buy_rr": round(float(np.mean(buy_rrs)), 2) if buy_rrs else 0.0,
                "avg_sell_drop_pct": round(float(np.mean(sell_drops)), 2) if sell_drops else 0.0,
                "market_breadth": "BULLISH" if len(buy_stocks) > len(sell_stocks) else ("BEARISH" if len(sell_stocks) > len(buy_stocks) else "NEUTRAL"),
                "top_buy_pick": buy_stocks[0]["symbol"] if buy_stocks else None,
                "top_sell_pick": sell_stocks[0]["symbol"] if sell_stocks else None,
                "macro_regime": funnel_meta["macro_regime"],
                "quant_regime": macro_info.get("quant_regime", "BULL_TREND"),
                "crash_lock_active": funnel_meta["crash_lock_active"],
                "vix_3d_change_pct": macro_info.get("vix_3d_change_pct", 0.0),
                "distribution_days_25d": macro_info.get("distribution_days_25d", 0),
                "position_size_mult": macro_info.get("position_size_mult", 1.0),
                "zero_stock_reason": funnel_meta["zero_stock_reason"],
                "funnel_stages": funnel_meta["stages"],
                "cap_breakdown": funnel_meta["cap_breakdown"],
                "veto_breakdown": dict(sorted(veto_breakdown.items(), key=lambda kv: kv[1], reverse=True)),
            }

            output = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "sector": norm_sector,
                "macro_regime": funnel_meta["macro_regime"],
                "quant_regime": macro_info.get("quant_regime", "BULL_TREND"),
                "total_scanned": len(target_symbols),
                "stocks_scanned": len(target_symbols),
                "setups_found": len(top_setups),
                "summary": summary,
                "buy_stocks": buy_stocks,
                "sell_stocks": sell_stocks,
                "hold_stocks": hold_stocks,
                "top_setups": top_setups,
                "all_results": all_results,
            }

            q_reg_upper = str(macro_info.get("quant_regime") or "").upper()
            m_reg_upper = str(funnel_meta["macro_regime"] or "").upper()
            allow_catalog = m_reg_upper not in ("SEVERE_CRASH",) and q_reg_upper not in ("BEAR_DISTRIBUTION",)
            if buy_stocks and force_refresh and allow_catalog:
                if q_reg_upper == "CHOP_RANGE":
                    elite_buys = [
                        s for s in buy_stocks
                        if float(s.get("total_score", 0.0) or 0.0) >= 82.0
                        and float(s.get("calibrated_win_prob", 0.0) or 0.0) >= 0.60
                        and float(s.get("expected_value_pct", 0.0) or 0.0) >= 3.2
                    ]
                else:
                    elite_buys = [s for s in buy_stocks if float(s.get("total_score", 0.0) or 0.0) >= 78.0]
                elite_buys.sort(key=_buy_profit_quality_key, reverse=True)
                capped_elite_buys = elite_buys[:3]
                if capped_elite_buys:
                    async def _auto_catalog_screener_buys(stocks_to_catalog):
                        try:
                            from backend.services.swing_audit_service import SwingAuditService
                            from backend.core.database import AsyncSessionLocal
                            async with AsyncSessionLocal() as audit_db:
                                if await SwingAuditService.is_closing_window_active(audit_db):
                                    logger.info("Skipping auto-catalog during Day-11 post-close window before 15:45 IST rollover.")
                                    return
                                filtered = await SwingAuditService.filter_cooldown_symbols(audit_db, stocks_to_catalog)
                                if filtered:
                                    await SwingAuditService.track_batch_swing_trades(
                                        db=audit_db,
                                        stocks=filtered,
                                    )
                        except Exception as ex:
                            logger.warning(f"Failed to auto-catalog screener buys into audit: {ex}")
                    asyncio.create_task(_auto_catalog_screener_buys(list(capped_elite_buys)))

            await cache_set(cache_key, output, ttl=get_dynamic_screener_ttl())
            if all_results:
                try:
                    await cache_set(lkg_key, output, ttl=43200)  # 12h Last-Known-Good fallback snapshot
                except Exception:
                    pass
            return output

        return await cache_manager.single_flight.execute(sf_key, _execute_scan)

    @staticmethod
    def get_all_sector_symbols() -> list[str]:
        """
        Returns a deduplicated list of all symbols across all 10 sector universes
        (NIFTY_50, BANKING, IT, AUTO, PHARMA, ENERGY/Oil & Resources, FMCG, METAL, MID_CAP, SMALL_CAP).
        """
        seen = set()
        all_symbols = []
        for sec_name, syms in SECTOR_UNIVERSES.items():
            for s in syms:
                norm = s.strip().upper()
                if norm not in seen:
                    seen.add(norm)
                    all_symbols.append(norm)
        return all_symbols

    @staticmethod
    async def run_all_sectors_screener(
        force_refresh: bool = False,
        min_score: float = 70.0,
        pace_seconds: float = 0.15,
    ) -> dict:
        """
        Runs multi-factor screening across ALL 10 screener sectors with Single-Flight coalescing
        and bounded pacing (max 4 concurrent workers) to strictly protect Fyers API budget.
        """
        cache_key = "screener_all_sectors_aggregated"
        if not force_refresh:
            cached = await cache_get(cache_key)
            if cached and isinstance(cached, dict) and "buy_stocks" in cached:
                logger.info("Returning cached multi-sector screener results")
                return cached

        async def _run_all() -> dict:
            if not force_refresh:
                cached_inner = await cache_get(cache_key)
                if cached_inner and isinstance(cached_inner, dict) and "buy_stocks" in cached_inner:
                    return cached_inner

            all_symbols = ScreenerService.get_all_sector_symbols()
            logger.info(f"Starting Multi-Sector Swing Screener for all {len(all_symbols)} unique symbols across {len(SECTOR_UNIVERSES)} sectors...")

            quotes_map = {}
            try:
                quotes_map = await market_data_service.fetch_quotes_bulk(all_symbols)
            except Exception as e:
                logger.debug(f"Failed to prefetch all-sectors bulk quotes: {e}")

            nifty_indicators = {}
            try:
                nifty_candles = await market_data_service.fetch_candles("^NSEI", "1d", limit=120)
                if nifty_candles and len(nifty_candles) >= 20:
                    nifty_indicators = await run_in_ml_executor(indicator_service.compute_all, nifty_candles)
            except Exception as e:
                logger.debug(f"Failed to prefetch Nifty indicators: {e}")

            prefetched_all_candles: dict[str, list[dict]] = {}
            try:
                from backend.data.ingestion.bhavcopy_service import bhavcopy_service
                prefetched_all_candles = await asyncio.wait_for(
                    bhavcopy_service.prefetch_local_daily_candles(all_symbols, min_bars=120, max_stale_days=5),
                    timeout=4.0,
                )
            except Exception:
                prefetched_all_candles = {}

            sem = asyncio.Semaphore(4)

            async def _scan_sym(idx: int, sym: str):
                async with sem:
                    if idx > 0 and pace_seconds > 0:
                        await asyncio.sleep(min(0.4, pace_seconds))
                    return await ScreenerService._analyze_symbol(
                        sym,
                        force_refresh=force_refresh,
                        prefetched_quote=quotes_map.get(sym),
                        prefetched_nifty_indicators=nifty_indicators,
                        prefetched_candles=prefetched_all_candles.get(sym),
                    )

            results = await asyncio.gather(
                *[_scan_sym(i, s) for i, s in enumerate(all_symbols)],
                return_exceptions=True,
            )

            all_results = []
            for res in results:
                if isinstance(res, dict) and res.get("total_score", 0) > 0 and not res.get("error"):
                    all_results.append(res)

            buy_stocks = [r for r in all_results if r.get("action") == "BUY" and float(r.get("total_score", 0) or 0) >= min_score]
            buy_stocks.sort(key=lambda x: float(x.get("total_score", 0) or 0), reverse=True)

            # Enforce macro crash lock in aggregated multi-sector sweep as well (`U-033`)
            from backend.services.market_funnel import assess_macro_stress_regime
            n_c_all = float((nifty_indicators or {}).get("close") or 0.0)
            n_e20_all = float((nifty_indicators or {}).get("ema_21") or (nifty_indicators or {}).get("ema_20") or 0.0)
            n_e50_all = float((nifty_indicators or {}).get("ema_50") or 0.0)
            vix_all = float(((quotes_map or {}).get("^INDIAVIX") or {}).get("price") or 15.0)
            macro_all = assess_macro_stress_regime(
                nifty_close=n_c_all,
                nifty_ema20=n_e20_all,
                nifty_ema50=n_e50_all,
                vix_level=vix_all,
            )
            if macro_all.get("crash_lock_active"):
                buy_stocks = []

            out = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "total_scanned": len(all_symbols),
                "sectors_scanned": list(SECTOR_UNIVERSES.keys()),
                "macro_regime": macro_all.get("quant_regime", macro_all.get("regime")),
                "crash_lock_active": bool(macro_all.get("crash_lock_active", False)),
                "buy_stocks": buy_stocks,
                "all_results": all_results,
                "setups_found": len(buy_stocks),
            }
            await cache_set(cache_key, out, ttl=get_dynamic_screener_ttl())
            if all_results:
                try:
                    await cache_set("screener_all_sectors_lkg", out, ttl=43200)
                except Exception:
                    pass
            return out

        return await cache_manager.single_flight.execute(
            f"sf:screener:all_sectors:{min_score}:{bool(force_refresh)}",
            _run_all,
        )

    @staticmethod
    async def get_cached_multi_sector_snapshot() -> dict:
        """
        Assemble the richest multi-sector screener snapshot across all 10 SECTOR_UNIVERSES
        from `screener_all_sectors_aggregated`, per-sector `screener_results_<SEC>` caches,
        and LKG snapshots without re-scanning unaffected sectors.
        """
        combined_by_sym: dict[str, dict] = {}
        sectors_loaded: list[str] = []
        scan_timestamps: list[str] = []

        def _ingest_payload(sec_label: str, payload: object, prefer: bool = False):
            if not isinstance(payload, dict):
                return
            ts = payload.get("timestamp")
            if isinstance(ts, str) and ts:
                scan_timestamps.append(ts)
            rows = payload.get("buy_stocks") or []
            if not rows and payload.get("all_results"):
                rows = [r for r in payload.get("all_results", []) if isinstance(r, dict) and r.get("action") == "BUY"]
            if rows and sec_label not in sectors_loaded:
                sectors_loaded.append(sec_label)
            for r in rows:
                if not isinstance(r, dict):
                    continue
                sym = str(r.get("symbol") or "").upper().strip()
                if not sym:
                    continue
                if prefer or sym not in combined_by_sym:
                    combined_by_sym[sym] = r

        try:
            agg = await cache_get("screener_all_sectors_aggregated")
            if isinstance(agg, dict) and (agg.get("buy_stocks") or agg.get("all_results")):
                _ingest_payload("AGGREGATED_10_SECTORS", agg, prefer=True)
                for s in (agg.get("sectors_scanned") or []):
                    if s not in sectors_loaded:
                        sectors_loaded.append(s)
        except Exception:
            pass

        for sec_key in SECTOR_UNIVERSES.keys():
            try:
                sec_res = await cache_get(f"screener_results_{sec_key}")
                if isinstance(sec_res, dict) and (sec_res.get("buy_stocks") or sec_res.get("all_results")):
                    _ingest_payload(sec_key, sec_res, prefer=True)
                    continue
                sec_lkg = await cache_get(f"screener_lkg_{sec_key}")
                if isinstance(sec_lkg, dict) and (sec_lkg.get("buy_stocks") or sec_lkg.get("all_results")):
                    _ingest_payload(sec_key, sec_lkg, prefer=False)
            except Exception:
                continue

        if not combined_by_sym:
            try:
                agg_lkg = await cache_get("screener_all_sectors_lkg")
                if isinstance(agg_lkg, dict):
                    _ingest_payload("LKG_10_SECTORS", agg_lkg, prefer=False)
            except Exception:
                pass

        return {
            "buy_stocks": list(combined_by_sym.values()),
            "sectors_loaded": sectors_loaded,
            "scan_timestamp": max(scan_timestamps) if scan_timestamps else None,
        }

    @staticmethod
    async def _analyze_symbol(
        symbol: str,
        force_refresh: bool = False,
        prefetched_quote: Optional[dict] = None,
        prefetched_nifty_indicators: Optional[dict] = None,
        prefetched_candles: Optional[list[dict]] = None,
        prefetched_regime_info: Optional[dict] = None,
        prefetched_sector_rrg: Optional[dict] = None,
        prefetched_global_macro: Optional[dict] = None,
        prefetched_delivery_meta: Optional[dict] = None,
    ) -> dict:
        """Analyze a single symbol across all three dimensions."""
        cache_key = f"screener_analysis:{symbol}"
        if not force_refresh:
            cached = await cache_get(cache_key)
            if cached:
                return cached

        try:
            # 1. Fetch Data with strict per-source time budgets so hung scrapers cannot freeze batch scans
            # Fast-path candles when Stage 2 Bhavcopy funnel already preloaded local 1D DB bars (0 external calls)
            if prefetched_candles and isinstance(prefetched_candles, list) and len(prefetched_candles) >= 30:
                async def _resolved_candles():
                    return prefetched_candles
                candles_task = _resolved_candles()
            else:
                candles_task = asyncio.wait_for(
                    market_data_service.fetch_candles(symbol, "1d", limit=250),
                    timeout=14.0,
                )

            # Fast-path quote: use pre-fetched bulk quote if valid
            if prefetched_quote and prefetched_quote.get("price", 0) > 0:
                async def _resolved_quote():
                    return prefetched_quote
                quote_task = _resolved_quote()
            else:
                quote_task = asyncio.wait_for(market_data_service.fetch_quote(symbol), timeout=4.0)

            # Fundamentals (12h Redis cached) and corporate events (24h Redis cached) stay tightly bounded on misses
            info_task = asyncio.wait_for(market_data_service.get_stock_info(symbol), timeout=2.5)
            events_task = asyncio.wait_for(market_data_service.fetch_corporate_events(symbol), timeout=2.0)

            # News scraping with tight 1.2s timeout to prevent external RSS stalls
            from backend.data.ingestion.news_scraper import fetch_stock_news
            async def _guarded_news():
                try:
                    return await asyncio.wait_for(fetch_stock_news(symbol), timeout=1.2)
                except Exception:
                    return []
            news_task = _guarded_news()
            
            candles, quote, info, events, news = await asyncio.gather(
                candles_task, quote_task, info_task, events_task, news_task, return_exceptions=True
            )

            if isinstance(candles, Exception) or not candles:
                try:
                    from backend.data.ingestion.bhavcopy_service import bhavcopy_service
                    db_fb = await asyncio.wait_for(
                        bhavcopy_service.prefetch_local_daily_candles([symbol], min_bars=30, max_stale_days=21),
                        timeout=2.0,
                    )
                    candles = db_fb.get(symbol.strip().upper(), [])
                except Exception:
                    candles = []
            if isinstance(candles, Exception) or not candles:
                return {"symbol": symbol, "error": "Insufficient data"}
            if isinstance(quote, Exception) or not isinstance(quote, dict): quote = {}
            if isinstance(info, Exception) or not isinstance(info, dict): info = {}
            if isinstance(events, Exception) or not isinstance(events, dict): events = {}
            if isinstance(news, Exception) or not isinstance(news, list): news = []

            # Fetch & classify live corporate actions (Bonus / Split / Demerger / Merger / Rights)
            # and normalize candles BEFORE indicators, signals, LightGBM, BiLSTM & Transformer execute.
            from backend.services.corporate_actions_service import corporate_actions_service
            try:
                corp_actions = await asyncio.wait_for(
                    corporate_actions_service.fetch_live_corporate_actions(symbol, news_articles=news),
                    timeout=2.0,
                )
            except Exception:
                corp_actions = {"splits": list(events.get("splits") or []), "restructuring_events": [], "news_events": []}
            if events.get("splits") and isinstance(corp_actions, dict) and not corp_actions.get("splits"):
                corp_actions["splits"] = list(events.get("splits") or [])

            candles, corp_meta = corporate_actions_service.adjust_candles_for_corporate_actions(
                candles,
                symbol=symbol,
                corp_actions=corp_actions,
                live_quote=quote if isinstance(quote, dict) else None,
            )

            # Synchronize candle tip with live quote to ensure latest bar and indicators reflect CMP
            if quote:
                candles = market_data_service.synchronize_candle_tip(candles, quote)

            nifty_candles = None
            if not prefetched_nifty_indicators:
                try:
                    nifty_candles = await market_data_service.fetch_candles("^NSEI", "1d", limit=120)
                except Exception as e:
                    logger.warning(f"Failed to fetch Nifty for RS: {e}")

            def _safe_float(v):
                try:
                    if v is None:
                        return 0.0
                    return float(v)
                except (ValueError, TypeError):
                    return 0.0

            info = info or {}
            mcap_raw = _safe_float(info.get("market_cap", 0))

            # 2.5 & 3: Offload indicator crunching, signal evaluation & Tri-Model AI scoring
            # onto bounded ML executor (keeping asyncio event loop 100% responsive)
            indicators, signals, ai_res = await run_in_ml_executor(
                ScreenerService._compute_symbol_scoring_sync,
                candles,
                symbol,
                prefetched_nifty_indicators,
                nifty_candles,
                info,
                mcap_raw,
            )
            sig = signals[0] if signals else {}

            # Extract the raw 0-100 technical score from the new signal engine
            tech_raw = sig.get("composite_rating", 50)
            
            # 4. Comprehensive Fundamental & Valuation Analysis (35% Weight)
            # Evaluates all key valuation, profitability, solvency, and balance sheet ratios
            fund_score = 50
                
            roe = _safe_float(info.get("roe", 0))
            if roe > 0.18: fund_score += 18
            elif roe > 0.12: fund_score += 10
            elif roe < 0: fund_score -= 15
            
            roce = _safe_float(info.get("roce") or info.get("roa", 0))
            if roce > 0.15: fund_score += 12
            elif roce > 0.10: fund_score += 6
            elif roce < 0: fund_score -= 10
            
            debt_eq = _safe_float(info.get("debt_to_equity", 0))
            if debt_eq < 0.5: fund_score += 15
            elif debt_eq < 1.0: fund_score += 10
            elif debt_eq > 2.0: fund_score -= 15
            elif debt_eq > 3.0: fund_score -= 20
                
            rev_growth = _safe_float(info.get("revenue_growth", 0))
            if rev_growth > 0.20: fund_score += 18
            elif rev_growth > 0.10: fund_score += 10
            elif rev_growth < -0.05: fund_score -= 12
            
            pe = _safe_float(info.get("pe_ratio", 0))
            fwd_pe = _safe_float(info.get("forward_pe", 0))
            if 0 < pe < 22: fund_score += 15
            elif 22 <= pe < 35: fund_score += 8
            elif pe > 60: fund_score -= 12
            elif pe < 0: fund_score -= 15

            # Valuation expansion bonus if forward PE is lower than current PE (earnings accelerating)
            if 0 < fwd_pe < pe:
                fund_score += 5

            cur_ratio = _safe_float(info.get("current_ratio", 0))
            if cur_ratio >= 1.5: fund_score += 8
            elif 0 < cur_ratio < 1.0: fund_score -= 8

            ebitda = _safe_float(info.get("ebitda", 0))
            if ebitda > 0: fund_score += 5

            # Market Cap Segmentation (4-tier unified resolver) & Fast Growth Classification
            from backend.services.ai_engine import resolve_cap_segment
            market_cap_val = _safe_float(info.get("market_cap", 0))
            cap_segment = resolve_cap_segment(symbol, market_cap_val)

            is_fast_growth = (rev_growth >= 0.15 and roe >= 0.14 and debt_eq < 1.2)
            if is_fast_growth:
                fund_score += 8  # Quality compounding bonus

            if events.get("dividends"):
                fund_score += 4  # Bonus for returning capital to shareholders

            # U-070..U-073: Piotroski F-Score proxy, PEG sanity, Promoter Pledge & FCF/IC safety
            piotroski_pts = sum([
                1 if roe > 0 else 0,
                1 if roce > 0.10 else 0,
                1 if ebitda > 0 else 0,
                1 if _safe_float(info.get("free_cash_flow", info.get("fcf", 0))) > 0 else 0,
                1 if debt_eq < 0.8 else 0,
                1 if cur_ratio >= 1.2 else 0,
                1 if rev_growth > 0.05 else 0,
            ])
            if piotroski_pts >= 6:
                fund_score += 6
            elif piotroski_pts <= 2:
                fund_score -= 6

            eps_g = _safe_float(info.get("earnings_growth", rev_growth))
            if pe > 0 and eps_g > 0.05:
                peg = pe / (eps_g * 100.0)
                if peg <= 1.2:
                    fund_score += 5
                elif peg > 3.5:
                    fund_score -= 6

            pledge_pct = _safe_float(info.get("promoter_pledge_pct", 0))
            if pledge_pct > 15.0:
                fund_score -= 18

            int_cov = _safe_float(info.get("interest_coverage", 0))
            if 0 < int_cov < 2.0:
                fund_score -= 10
                
            if events.get("earnings_date"):
                try:
                    edate = datetime.fromisoformat(events["earnings_date"][:10]).replace(tzinfo=timezone.utc)
                    if 0 < (edate - datetime.now(timezone.utc)).days <= 14:
                        fund_score -= 5  # Slight penalty for upcoming earnings risk/volatility
                except:
                    pass
            
            fund_score = max(0, min(100, fund_score))
            
            # 4. News Sentiment Score (25% Weight)
            nlp_result = nlp_engine_service.analyze_headlines(news, events=events)
            compound = nlp_result.get("compound_score", 0.0)
            # Normalize -1 to +1 into 0 to 100
            sentiment_score = ((compound + 1) / 2) * 100
            sentiment_score = max(0, min(100, sentiment_score))
            
            # 5. Composite Conviction Score via 6-Agent Quant Committee + Queue B Expectancy
            from backend.services.agents.quant_committee import QuantCommittee

            live_price = float(quote.get("price", 0.0)) if quote and quote.get("price") else 0.0
            last_candle_price = float(candles[-1]["close"]) if candles else 0.0
            current_price = live_price if live_price > 0 else last_candle_price

            deliv_meta_val = (prefetched_quote or {}).get("delivery_pct") if isinstance(prefetched_quote, dict) else None
            avg_to_meta_val = (prefetched_quote or {}).get("avg_turnover_cr") if isinstance(prefetched_quote, dict) else None
            ml_feat_raw = ai_res.get("latest_feature_vector") if isinstance(ai_res, dict) else None
            ml_feat_vec = np.asarray(ml_feat_raw, dtype=np.float32) if isinstance(ml_feat_raw, list) else None

            resolved_sec = resolve_stock_sector(symbol, info.get("sector"))
            committee = QuantCommittee.evaluate(
                symbol=symbol,
                candles=candles,
                current_price=current_price,
                indicators=indicators or {},
                ai_res=ai_res if isinstance(ai_res, dict) else {},
                fund_score=fund_score,
                sentiment_score=sentiment_score,
                tech_raw=tech_raw,
                nifty_ind=prefetched_nifty_indicators,
                delivery_pct=float(deliv_meta_val) if deliv_meta_val is not None else None,
                avg_turnover_cr=float(avg_to_meta_val) if avg_to_meta_val is not None else None,
                cap_segment=cap_segment,
                sector=resolved_sec,
                ml_feature_vector=ml_feat_vec,
                require_liquidity_check=bool(avg_to_meta_val is not None),
                info=info,
            )

            raw_conviction = float(committee["institutional_score"])

            chartist_info: dict = {}
            try:
                from backend.services.chartist_engine import compute_chartist_analysis
                chartist_info = compute_chartist_analysis(candles, indicators=indicators, events=events)
                if chartist_info.get("available"):
                    raw_conviction += float(chartist_info.get("chartist_score_delta") or 0.0) * 0.5
            except Exception:
                chartist_info = {}

            # Extract Phase 1 context (packed via `_phase1_ctx` inside prefetched_nifty_indicators or direct args)
            _p1_ctx = (prefetched_nifty_indicators or {}).get("_phase1_ctx") if isinstance(prefetched_nifty_indicators, dict) else {}
            _p1_ctx = _p1_ctx if isinstance(_p1_ctx, dict) else {}
            regime_ctx = prefetched_regime_info or _p1_ctx.get("regime_info") or {}
            sector_rrg_map = prefetched_sector_rrg or _p1_ctx.get("sector_rrg") or {}
            global_macro_ctx = prefetched_global_macro or _p1_ctx.get("global_macro") or {}
            deliv_ctx = prefetched_delivery_meta or _p1_ctx.get("delivery_meta") or {}

            # Global macro USD/INR FX & sovereign yield tilt (`U-038`, `U-045`) + Delivery Z-score / Bulk deal boost (`U-054`, `U-069`)
            from backend.services.regime_engine import SCREENER_TO_SECTOR_INDEX, compute_sector_macro_tilt
            raw_conviction += compute_sector_macro_tilt(resolved_sec, global_macro_ctx)
            deliv_val_z = float(deliv_ctx.get("delivery_value_z") or 0.0) if isinstance(deliv_ctx, dict) else 0.0
            bulk_5d_rs = float(deliv_ctx.get("bulk_net_5d_rs") or 0.0) if isinstance(deliv_ctx, dict) else 0.0
            if deliv_val_z >= 1.5:
                raw_conviction += 2.5
            if bulk_5d_rs > 0:
                raw_conviction += 1.5

            # Macro Market Regime Check & Dynamic Regime Thresholds (`U-049`)
            market_defense_active = False
            market_regime = str(regime_ctx.get("quant_regime") or "NORMAL")
            nifty_rs = float(indicators.get("rs_momentum_20d", 0.0)) if indicators else 0.0
            is_nifty_bearish = bool(committee["is_nifty_bearish"])

            if is_nifty_bearish:
                if market_regime == "NORMAL":
                    market_regime = "BEARISH_MARKET_REGIME"
                market_defense_active = True
                buy_threshold = 78.0
            else:
                buy_threshold = 74.0
            if isinstance(regime_ctx, dict) and regime_ctx.get("min_buy_score"):
                buy_threshold = max(buy_threshold, float(regime_ctx["min_buy_score"]))

            # If stock is genuinely selling off in a weak/lagging regime, enforce defensive filtering;
            # never penalize healthy positive compounders by -10 just because Nifty surged strongly.
            stock_ret_20d = float(indicators.get("price_return_20d", 0.0) or 0.0) if indicators else 0.0
            if is_nifty_bearish and nifty_rs < -0.05 and raw_conviction < 75:
                raw_conviction -= 8
                market_defense_active = True
                market_regime = "UNDERPERFORMING_MARKET"
            elif not is_nifty_bearish and nifty_rs < -0.08 and stock_ret_20d < -0.02 and raw_conviction < 72:
                raw_conviction -= 5
                market_defense_active = True
                market_regime = "UNDERPERFORMING_MARKET"
            elif is_fast_growth and raw_conviction >= 65:
                raw_conviction += 5  # Rewarding proven fundamental momentum

            # Extract ML ensemble, trend strength, and momentum metrics prior to BUY/HOLD classification
            ml_probs = ai_res.get("probabilities") or {} if isinstance(ai_res, dict) else {}
            ml_p_buy = float(ml_probs.get("buy", 0.0) or 0.0)
            ml_p_sell = float(ml_probs.get("sell", 0.0) or 0.0)
            ml_conf = float(ai_res.get("confidence", 0.5) or 0.5) if isinstance(ai_res, dict) else 0.5
            nlp_compound = float(nlp_result.get("compound_score", 0.0)) if isinstance(nlp_result, dict) else 0.0

            rsi_val = float(indicators.get("rsi_14") or indicators.get("rsi") or 55.0) if indicators else 55.0
            adx_val = float(indicators.get("adx_14") or indicators.get("adx") or 22.0) if indicators else 22.0
            daily_chg_pct = float(quote.get("change_pct") or 0.0) if isinstance(quote, dict) else 0.0

            # ML + Sweet-Spot RSI conviction confluence boost (works with both raw and 3-class directional probabilities)
            ml_dir_buy = ml_p_buy / max(1e-6, ml_p_buy + ml_p_sell)
            if (ml_p_buy >= 0.55 or (ml_dir_buy >= 0.58 and float(committee["calibrated_win_prob"]) >= 0.52)) and ml_conf >= 0.58 and 46.0 <= rsi_val <= 68.0 and not is_nifty_bearish:
                raw_conviction += 4.0

            total_score = max(0.0, min(100.0, raw_conviction))

            # 6. Generate "Best Price to Buy" & Queue-B Calibrated Structural Trade Setup
            raw_atr = indicators.get("atr_14") if indicators else 0.0
            # Enforce a minimum ATR (e.g. 1.5% of price) so target/SL are never exactly entry price
            atr = max(float(raw_atr) if raw_atr is not None else 0.0, current_price * 0.015)
            atr_pct = (atr / current_price) if current_price > 0 else 0.0
            # Cap ATR used in setup geometry so extreme/unadjusted historical bars cannot invert SL/target bounds
            atr_safe = min(atr, current_price * 0.06) if current_price > 0 else atr

            # Structural reference levels for optimal entry analysis
            ema_21 = float(indicators.get("ema_21") or 0.0) if indicators else 0.0
            ema_9 = float(indicators.get("ema_9") or 0.0) if indicators else 0.0
            ema_50 = float(indicators.get("ema_50") or 0.0) if indicators else 0.0
            ema_200 = float(indicators.get("ema_200") or indicators.get("sma_200") or 0.0) if indicators else 0.0
            bb = indicators.get("bb") or {}
            bb_mid = float(bb.get("middle") or 0.0)

            recent_lows = [float(c["low"]) for c in candles[-10:] if isinstance(c, dict) and "low" in c] if candles else []
            recent_highs = [float(c["high"]) for c in candles[-10:] if isinstance(c, dict) and "high" in c] if candles else []
            recent_20_lows = [float(c["low"]) for c in candles[-20:] if isinstance(c, dict) and c.get("low") is not None] if candles else []
            recent_20_highs = [float(c["high"]) for c in candles[-20:] if isinstance(c, dict) and c.get("high") is not None] if candles else []
            has_anomalous_spike = bool(
                current_price > 0
                and (
                    (recent_20_highs and max(recent_20_highs) > current_price * 2.2)
                    or (recent_20_lows and min(recent_20_lows) < current_price * 0.45)
                )
            )
            swing_low = min(recent_lows) if recent_lows else current_price - (1.0 * atr_safe)
            swing_high = max(recent_highs) if recent_highs else current_price + (1.0 * atr_safe)
            swing_low_safe = max(swing_low, current_price * 0.70) if current_price > 0 else swing_low
            swing_high_safe = min(swing_high, current_price * 1.45) if current_price > 0 else swing_high

            sl_atr_mult = float(committee.get("sl_atr_mult") or (1.25 if cap_segment == "LARGE_CAP" else 1.5))
            t1_fraction = float(committee.get("t1_ratchet_fraction") or 0.55)

            def _clamp_risk_distance(entry_px: float, raw_dist: float) -> float:
                """Enforce realistic 11-day ATR risk bounds (`<=4.2%` Large Cap, `<=6.2%` Small/Mid) so T2 (+2x) stays achievable."""
                min_pct = 0.015 if cap_segment == "LARGE_CAP" else 0.020
                max_pct = 0.042 if cap_segment == "LARGE_CAP" else 0.062
                atr_mult_max = 1.85 if cap_segment == "LARGE_CAP" else 2.5
                max_dist = max(entry_px * min_pct, min(entry_px * max_pct, atr_mult_max * atr_safe))
                min_dist = min(max_dist * 0.85, max(entry_px * min_pct, min(sl_atr_mult, 1.45) * atr_safe))
                return max(min_dist, min(max_dist, raw_dist))

            # Phase 1 checks: T2T series, ASM/GSM surveillance, Earnings blackout, and Sector RRG Gate
            is_t2t_flag = bool((deliv_ctx or {}).get("is_t2t") or (info or {}).get("is_t2t") or str((info or {}).get("series") or "").upper() in ("BE", "BZ", "T", "XT"))
            surv_stage = (deliv_ctx or {}).get("surveillance_stage") or (info or {}).get("surveillance_stage")
            earnings_check = corporate_actions_service.check_earnings_blackout(corp_actions or events)
            sec_idx_sym = SCREENER_TO_SECTOR_INDEX.get(resolved_sec)
            sec_rrg_item = sector_rrg_map.get(sec_idx_sym) if (sec_idx_sym and isinstance(sector_rrg_map, dict)) else None

            # High-Precision BUY & Safety Vetoes (Data Hygiene + Surveillance/T2T + Earnings Blackout + Sector Gate + Advisory Hard-Block + Trend/200-EMA + Overbought)
            buy_veto_reason: Optional[str] = None
            hygiene_report = committee["hygiene"]
            adv_obj = committee.get("professional_advisory") or {}
            adv_consensus = str(adv_obj.get("consensus") or "").upper()
            if total_score > 40:
                # Universal safety vetoes block BUY and strip misleading "accumulation near Support" advice on HOLD
                if atr_pct > 0.14 or has_anomalous_spike or not hygiene_report.is_valid:
                    buy_veto_reason = (
                        f"Data Integrity / Anomalous Spike Veto ({hygiene_report.veto_reason or f'ATR {atr_pct * 100:.1f}%/day'}); held for data safety."
                    )
                elif not hygiene_report.is_tradable:
                    buy_veto_reason = f"Liquidity / Circuit-Lock Firewall Veto ({hygiene_report.veto_reason})."
                elif is_t2t_flag:
                    buy_veto_reason = "T2T / Illiquid Settlement Series Exclusion (BE/BZ/T) -> HOLD."
                elif str(surv_stage or "").upper() in ("STAGE_II", "GSM_STAGE_II", "GSM_STAGE_III", "GSM_STAGE_IV"):
                    buy_veto_reason = f"Exchange ASM/GSM Surveillance Veto ({surv_stage}) -> HOLD."
                elif adv_consensus == "DO_NOT_ENTER":
                    ca_flags = ", ".join((adv_obj.get("ca_forensic") or {}).get("red_flags") or [])
                    sec_flags = ", ".join((adv_obj.get("security_analyst") or {}).get("integrity_alerts") or [])
                    detail = ca_flags or sec_flags or "CA/Security hard-block"
                    buy_veto_reason = f"Advisory Panel Hard-Block Veto -> HOLD ({detail})."

            if buy_veto_reason is None and total_score >= buy_threshold:
                if earnings_check.get("in_blackout"):
                    buy_veto_reason = f"{earnings_check['reason']} -> HOLD."
                elif sec_rrg_item and not sec_rrg_item.get("sector_gate_pass", True):
                    buy_veto_reason = (
                        f"Sector Index Gate ({sec_rrg_item.get('name', sec_idx_sym)} below 20-EMA & {sec_rrg_item.get('quadrant', 'LAGGING')}) -> HOLD."
                    )
                elif chartist_info.get("chartist_veto_reason"):
                    buy_veto_reason = str(chartist_info["chartist_veto_reason"])
                elif committee["is_high_uncertainty"]:
                    buy_veto_reason = f"High ML Model Disagreement ({committee['model_disagreement']:.2f}); awaiting clearer consensus."
                elif ml_p_sell >= 0.58 and ml_conf >= 0.55:
                    buy_veto_reason = f"ML Ensemble bearish veto (SELL {ml_p_sell * 100:.0f}% >= 58%)."
                elif ema_200 > 0 and current_price < ema_200 * 0.985:
                    buy_veto_reason = f"Long-term downtrend veto (CMP ₹{current_price:.2f} below 200-EMA ₹{ema_200:.2f})."
                elif ema_50 > 0 and current_price < ema_50 * 0.992:
                    buy_veto_reason = f"Downtrend filter (CMP ₹{current_price:.2f} < 50-EMA ₹{ema_50:.2f}); await trend reclaim."
                elif ema_21 > 0 and ema_50 > 0 and ema_21 < ema_50 * 0.992:
                    buy_veto_reason = f"Bearish EMA cross (21-EMA ₹{ema_21:.2f} < 50-EMA ₹{ema_50:.2f}); await trend alignment."
                elif rsi_val > 65.0 or rsi_val < 44.0:
                    buy_veto_reason = f"Exhaustion / weak momentum filter (RSI {rsi_val:.1f} outside 44–65 swing zone)."
                elif ema_21 > 0 and (current_price - ema_21) > 1.8 * atr_safe:
                    buy_veto_reason = f"Over-extended above 21-EMA (CMP ₹{current_price:.2f} > +1.8x ATR above ₹{ema_21:.2f}); await pullback."
                elif daily_chg_pct <= (-2.8 if (ema_21 > 0 and current_price < ema_21) else -3.8):
                    buy_veto_reason = f"Steep intraday selloff filter ({daily_chg_pct:+.1f}% today); await stabilization."
                elif ema_21 > 0 and current_price < ema_21 and daily_chg_pct <= -1.5 and candles:
                    # Falling-knife red candle filter: block BUY if closing near bottom 25% of today's session range
                    last_bar = candles[-1] if isinstance(candles[-1], dict) else {}
                    b_hi = float(last_bar.get("high") or current_price)
                    b_lo = float(last_bar.get("low") or current_price)
                    rng_b = b_hi - b_lo
                    close_pos = ((current_price - b_lo) / rng_b) if rng_b > 0 else 0.5
                    if close_pos < 0.25:
                        buy_veto_reason = f"Falling-knife intraday distribution (CMP ₹{current_price:.2f} near day low, {daily_chg_pct:+.1f}%); wait for base stabilization."
                elif adx_val < 18.0 and ml_p_buy < 0.55 and ml_dir_buy < 0.60:
                    buy_veto_reason = f"Low trend strength filter (ADX {adx_val:.1f} < 18 without ML BUY confirmation)."

            if total_score >= buy_threshold and buy_veto_reason is None:
                action = "BUY"
                # Determine "Best Price to Buy" (Optimal Entry Zone) vs Current Market Price
                # Support BOTH Pre-Breakout Trigger (Best Buy > CMP, e.g. CMP 400 -> Trigger 415 -> +12% Target)
                # AND Shallow Confluence Dip (CMP <= Best Buy or approaching 21-EMA support)
                ref_support = ema_21 if ema_21 > 0 else (bb_mid if bb_mid > 0 else current_price - (0.5 * atr_safe))
                is_coiled_pre_breakout = (
                    swing_high_safe > current_price * 1.005
                    and current_price >= swing_high_safe * 0.935
                    and (swing_high_safe - current_price) <= max(1.8 * atr_safe, current_price * 0.06)
                    and ema_21 > 0
                    and current_price >= ema_21 * 0.995
                    and current_price <= ref_support + (0.65 * atr_safe)
                )

                if is_coiled_pre_breakout:
                    entry_type = "BREAKOUT_CONFIRMATION"
                    optimal_entry_price = round(max(current_price * 1.005, swing_high_safe + (0.10 * atr_safe)), 2)
                    entry_zone = f"Above ₹{optimal_entry_price:.2f} (Pre-Breakout Trigger)"
                    entry_advice = (
                        f"Coiled below resistance ₹{swing_high_safe:.2f} (CMP ₹{current_price:.2f}). "
                        f"Place Trigger/GTT BUY above Best Buy ₹{optimal_entry_price:.2f} on confirmed volume breakout."
                    )
                elif current_price > ref_support + (0.25 * atr_safe):
                    entry_type = "PULLBACK_DIP_BUY"
                    confluence_px = float(committee.get("confluence_best_buy") or 0.0)
                    raw_dip = current_price - (0.25 * atr_safe)
                    if ref_support <= confluence_px < current_price:
                        raw_dip = 0.65 * raw_dip + 0.35 * confluence_px
                    optimal_entry_price = round(min(current_price - 0.08 * atr_safe, max(ref_support, raw_dip)), 2)
                    entry_zone = f"₹{optimal_entry_price - 0.15*atr_safe:.2f} – ₹{optimal_entry_price + 0.15*atr_safe:.2f} (Shallow Dip to 21-EMA Support)"
                    entry_advice = f"Pre-Buy Limit Entry: CMP ₹{current_price:.2f} approaching Best Buy ₹{optimal_entry_price:.2f} (POC ₹{committee['poc']:.2f}, 21-EMA support). Set Limit/GTT buy to maximize T2 R:R."
                elif swing_high_safe - current_price <= (0.25 * atr_safe) and current_price >= swing_high_safe * 0.99:
                    entry_type = "BREAKOUT_CONFIRMATION"
                    optimal_entry_price = round(max(current_price * 1.005, swing_high_safe + (0.10 * atr_safe)), 2)
                    entry_zone = f"Above ₹{optimal_entry_price:.2f} (Pre-Breakout Trigger)"
                    entry_advice = (
                        f"Testing resistance at ₹{swing_high_safe:.2f} (CMP ₹{current_price:.2f}). "
                        f"Place Trigger/GTT BUY above Best Buy ₹{optimal_entry_price:.2f} on confirmed volume breakout."
                    )
                else:
                    entry_type = "SUPPORT_ACCUMULATION"
                    optimal_entry_price = round(current_price, 2)
                    entry_zone = f"₹{current_price - 0.15*atr_safe:.2f} – ₹{current_price + 0.15*atr_safe:.2f} (Support Base Level)"
                    entry_advice = "Price is at the optimal accumulation zone near support base. Suitable for immediate entry."

                # ── ML-DRIVEN & ATR-ADAPTIVE DYNAMIC SETUP ──
                # 1. Structural Stop Loss: Anchored sensibly near swing floor / ATR width without pushing T2 unreachable
                structural_sl = max(swing_low_safe - (0.35 * atr_safe), optimal_entry_price - (1.45 * atr_safe))
                risk_distance = _clamp_risk_distance(optimal_entry_price, optimal_entry_price - structural_sl)
                stop_loss = max(0.05, round(optimal_entry_price - risk_distance, 2))
                risk_amount = max(0.01, optimal_entry_price - stop_loss)

                # 2. Structural Technical Resistance Levels (R1, R2, R3)
                r1 = max(swing_high_safe, optimal_entry_price + (1.2 * atr_safe))
                
                bb_dict = indicators.get("bb") or {}
                bb_upper = float(bb_dict.get("upper") or 0.0)
                swing_range = max(atr_safe, swing_high_safe - swing_low_safe)
                fib_1272 = swing_high_safe + (0.272 * swing_range)
                r2_candidates = [fib_1272, optimal_entry_price + (2.0 * atr_safe)]
                if optimal_entry_price < bb_upper <= optimal_entry_price * 1.45:
                    r2_candidates.append(bb_upper)
                rr_target_mult = max(2.2, float((regime_ctx or {}).get("min_rr_floor") or 0.0))
                r2 = min(optimal_entry_price + (max(2.6, rr_target_mult + 0.15) * risk_amount), max(r2_candidates))

                fib_1618 = swing_high_safe + (0.618 * swing_range)
                r3 = max(fib_1618, r2 + (1.5 * atr_safe))

                # 3. Machine Learning & NLP Sentiment Modulation (probabilities extracted above)
                if ml_conf >= 0.70 and ml_p_buy >= 0.55 and nlp_compound >= 0.0:
                    expansion_factor = min(1.0, (ml_conf - 0.70) / 0.30)
                    raw_target = r2 + (0.4 * (r3 - r2) * expansion_factor)
                elif ml_conf < 0.60 or market_regime == "UNDERPERFORMING_MARKET":
                    raw_target = min(r1, r2)
                else:
                    raw_target = r2

                # 4. Realistic 11-Day Holding Horizon Feasibility Constraint
                # Align target builder with runtime R:R floor (`>= 2.2:1` / regime floor), never inflating past realistic 11-day ATR ceiling.
                max_11d_gain = max(optimal_entry_price * 0.040, min(optimal_entry_price * 0.15, 3.8 * atr_safe))
                min_11d_gain = max(optimal_entry_price * 0.025, 1.8 * atr_safe)
                min_rr_dist = rr_target_mult * risk_amount
                if min_rr_dist <= max_11d_gain:
                    raw_target = max(raw_target, optimal_entry_price + min_rr_dist)

                target_gain_dist = raw_target - optimal_entry_price
                if target_gain_dist > max_11d_gain:
                    target = round(optimal_entry_price + max_11d_gain, 2)
                elif target_gain_dist < min_11d_gain:
                    target = round(optimal_entry_price + min_11d_gain, 2)
                else:
                    target = round(raw_target, 2)

                # Only lift to `rr_target_mult` when feasible within the 11-day ATR ceiling (otherwise let R:R gate honestly veto to HOLD).
                if min_rr_dist <= max_11d_gain and (target - optimal_entry_price) < min_rr_dist:
                    target = round(optimal_entry_price + min_rr_dist, 2)

                t2 = target
                t1 = round(optimal_entry_price + t1_fraction * (t2 - optimal_entry_price), 2)
                max_t3 = round(optimal_entry_price + min(optimal_entry_price * 0.28, 6.0 * atr_safe), 2)
                t3 = round(min(max_t3, max(r3, t2 + (1.5 * atr_safe))), 2)

            elif total_score <= 40:
                action = "SELL"
                ref_resistance = ema_21 if ema_21 > 0 else (bb_mid if bb_mid > 0 else current_price + (0.5 * atr_safe))
                if current_price < ref_resistance - (0.35 * atr_safe):
                    entry_type = "RALLY_SELL"
                    optimal_entry_price = min(ref_resistance, current_price + (0.40 * atr_safe))
                    optimal_entry_price = round(optimal_entry_price, 2)
                    entry_zone = f"₹{optimal_entry_price - 0.15*atr_safe:.2f} – ₹{optimal_entry_price + 0.15*atr_safe:.2f} (Rally to 21-EMA)"
                    entry_advice = f"Oversold bounce expected. Optimal short/exit on rally to ₹{optimal_entry_price:.2f}."
                elif current_price - swing_low_safe <= (0.25 * atr_safe):
                    entry_type = "BREAKDOWN"
                    optimal_entry_price = round(swing_low_safe - (0.10 * atr_safe), 2)
                    entry_zone = f"Below ₹{optimal_entry_price:.2f} (Breakdown Confirmation)"
                    entry_advice = f"Testing floor at ₹{swing_low_safe:.2f}. Enter short on breakdown below ₹{optimal_entry_price:.2f}."
                else:
                    entry_type = "MARKET_CMP"
                    optimal_entry_price = round(current_price, 2)
                    entry_zone = f"₹{current_price - 0.15*atr_safe:.2f} – ₹{current_price + 0.15*atr_safe:.2f} (Current Market Level)"
                    entry_advice = "Breakdown momentum active. Sell/Exit at current market price."

                structural_sl = swing_high_safe + (0.5 * atr_safe)
                risk_distance = _clamp_risk_distance(optimal_entry_price, structural_sl - optimal_entry_price)
                stop_loss = round(optimal_entry_price + risk_distance, 2)
                risk_amount = max(0.01, stop_loss - optimal_entry_price)
                
                s1 = min(swing_low_safe, optimal_entry_price - (1.2 * atr_safe))
                bb_dict = indicators.get("bb") or {}
                bb_lower = float(bb_dict.get("lower") or 0.0)
                s2_candidates = [optimal_entry_price - (2.0 * atr_safe)]
                if bb_lower > 0 and optimal_entry_price * 0.55 <= bb_lower < optimal_entry_price:
                    s2_candidates.append(bb_lower)
                s2 = min(s2_candidates)
                s3 = s2 - (1.5 * atr_safe)

                max_11d_drop = max(optimal_entry_price * 0.035, min(optimal_entry_price * 0.16, 4.2 * atr_safe))
                min_11d_drop = max(optimal_entry_price * 0.025, 1.4 * atr_safe)

                drop_dist = optimal_entry_price - s2
                if drop_dist > max_11d_drop:
                    target = round(optimal_entry_price - max_11d_drop, 2)
                elif drop_dist < min_11d_drop:
                    target = round(optimal_entry_price - min_11d_drop, 2)
                else:
                    target = round(s2, 2)

                # Maintain asymmetric risk:reward threshold >= 2.0:1
                if (optimal_entry_price - target) < (2.0 * risk_amount):
                    target = round(max(0.05, optimal_entry_price - (2.0 * risk_amount)), 2)

                t2 = target
                t1 = round(optimal_entry_price - 0.55 * (optimal_entry_price - t2), 2)
                min_t3 = round(max(0.05, optimal_entry_price - min(optimal_entry_price * 0.24, 5.5 * atr_safe)), 2)
                t3 = round(max(min_t3, min(s3, t2 - (1.5 * atr_safe))), 2)

            else:
                action = "HOLD"
                entry_type = "WAIT_VETOED" if buy_veto_reason else "CONSOLIDATION"
                
                # Structural support & resistance calculated from market structure & indicators
                supp = swing_low_safe if swing_low_safe > 0 else (bb_mid - 0.5 * atr_safe if bb_mid > 0 else current_price - (1.0 * atr_safe))
                res = swing_high_safe if swing_high_safe > 0 else (bb_mid + 0.5 * atr_safe if bb_mid > 0 else current_price + (1.0 * atr_safe))
                if res <= supp:
                    res = current_price + (1.5 * atr_safe)
                    supp = max(0.05, current_price - (1.5 * atr_safe))

                # Optimal entry is at the accumulation base (support zone) - below CMP or at support
                optimal_entry_price = round(max(0.05, supp + (0.15 * atr_safe)), 2)
                # Stop loss placed below support floor, clamped within sensible range
                hold_sl_dist = _clamp_risk_distance(optimal_entry_price, optimal_entry_price - (supp - (0.5 * atr_safe)))
                stop_loss = max(0.05, round(optimal_entry_price - hold_sl_dist, 2))
                risk_amount = max(0.01, optimal_entry_price - stop_loss)

                # Targets derived strictly from calculated resistance and channel expansion (bounded)
                t2_raw = round(res - (0.15 * atr_safe), 2)
                if t2_raw <= optimal_entry_price:
                    t2_raw = round(optimal_entry_price + (1.8 * risk_amount), 2)
                if total_score >= 65.0:
                    t2_raw = max(t2_raw, round(optimal_entry_price + (2.0 * risk_amount), 2))
                t2 = round(min(optimal_entry_price + min(optimal_entry_price * 0.20, 4.5 * atr_safe), t2_raw), 2)
                t1 = round(optimal_entry_price + 0.5 * (t2 - optimal_entry_price), 2)  # Midpoint of range
                max_hold_t3 = round(optimal_entry_price + min(optimal_entry_price * 0.28, 6.0 * atr_safe), 2)
                t3 = round(min(max_hold_t3, max(t2 + atr_safe, res + (1.0 * atr_safe))), 2)
                target = t2
                entry_zone = f"Support Base: ₹{supp:.2f} | Ceiling: ₹{res:.2f}"
                if buy_veto_reason:
                    entry_advice = f"Precision Veto -> HOLD: {buy_veto_reason} Support ₹{supp:.2f}, Resistance ₹{res:.2f}."
                else:
                    entry_advice = f"Range-bound consolidation. Stock is oscillating between Support (₹{supp:.2f}) and Resistance (₹{res:.2f}). Best entry is on accumulation near Support at ₹{optimal_entry_price:.2f} with Target ₹{target:.2f}."

            risk_amount = max(0.01, abs(optimal_entry_price - stop_loss))
            gain_pct = abs((target - optimal_entry_price) / optimal_entry_price) * 100 if optimal_entry_price > 0 else 0.0
            risk_pct = abs((optimal_entry_price - stop_loss) / optimal_entry_price) * 100 if optimal_entry_price > 0 else 0.0
            reward_to_risk = round(gain_pct / risk_pct, 2) if risk_pct > 0 else 2.5

            cmp_gain_pct = round(abs(target - current_price) / current_price * 100, 2) if current_price > 0 else 0.0
            cmp_risk_pct = round(abs(current_price - stop_loss) / current_price * 100, 2) if current_price > 0 else 0.0

            optimal_risk_amount = abs(optimal_entry_price - stop_loss)
            optimal_gain_pct = abs((target - optimal_entry_price) / optimal_entry_price) * 100 if optimal_entry_price > 0 else gain_pct
            optimal_risk_pct = abs((optimal_entry_price - stop_loss) / optimal_entry_price) * 100 if optimal_entry_price > 0 else risk_pct
            optimal_rr = round(optimal_gain_pct / optimal_risk_pct, 2) if optimal_risk_pct > 0 else 0.0
            
            targets_breakdown = [
                {
                    "level": "T1 (Conservative)",
                    "price": round(t1, 2),
                    "gain_pct": round(abs(t1 - optimal_entry_price) / optimal_entry_price * 100, 2) if optimal_entry_price > 0 else 0.0,
                    "cmp_gain_pct": round(abs(t1 - current_price) / current_price * 100, 2) if current_price > 0 else 0.0,
                    "reward_to_risk": round(abs(t1 - optimal_entry_price) / risk_amount, 2) if risk_amount > 0 else 0.0
                },
                {
                    "level": "T2 (Primary / Optimal)",
                    "price": round(t2, 2),
                    "gain_pct": round(abs(t2 - optimal_entry_price) / optimal_entry_price * 100, 2) if optimal_entry_price > 0 else 0.0,
                    "cmp_gain_pct": round(abs(t2 - current_price) / current_price * 100, 2) if current_price > 0 else 0.0,
                    "reward_to_risk": round(abs(t2 - optimal_entry_price) / risk_amount, 2) if risk_amount > 0 else 0.0
                },
                {
                    "level": "T3 (Extended Breakout)",
                    "price": round(t3, 2),
                    "gain_pct": round(abs(t3 - optimal_entry_price) / optimal_entry_price * 100, 2) if optimal_entry_price > 0 else 0.0,
                    "cmp_gain_pct": round(abs(t3 - current_price) / current_price * 100, 2) if current_price > 0 else 0.0,
                    "reward_to_risk": round(abs(t3 - optimal_entry_price) / risk_amount, 2) if risk_amount > 0 else 0.0
                }
            ]

            # Estimate holding days (Target / average daily range from optimal entry)
            base_days = max(3, int(round(abs(target - optimal_entry_price) / (atr if atr > 0 else 1))))
            max_days = base_days + max(3, int(base_days * 0.5))
            hold_time = f"{base_days} to {max_days} Days"

            is_below_best_buy = bool(current_price > 0 and optimal_entry_price > 0 and current_price <= optimal_entry_price)
            best_buy_gap_pct = (
                round(((current_price - optimal_entry_price) / optimal_entry_price) * 100.0, 2)
                if optimal_entry_price > 0
                else 0.0
            )
            entry_timing_status = (
                "AT_BEST_BUY" if (-4.0 <= best_buy_gap_pct <= 0.25)
                else ("PRE_BUY_APPROACHING" if (0.25 < best_buy_gap_pct <= 4.5)
                else ("EXTENDED_WAIT" if best_buy_gap_pct > 4.5 else "DEEP_SUPPORT"))
            )
            best_buy_discount_bonus = (
                18.0 if (-4.5 <= best_buy_gap_pct <= 0.0)
                else (12.0 if (0.0 < best_buy_gap_pct <= 1.2)
                else (7.0 if (1.2 < best_buy_gap_pct <= 3.5) else (-10.0 if best_buy_gap_pct > 4.5 else 2.0)))
            )
            rr_val = round(gain_pct / risk_pct, 2) if risk_pct > 0 else 2.5

            trade_plan_payload = {
                "current_price": round(current_price, 2),
                "cmp": round(current_price, 2),
                "best_buy_price": round(optimal_entry_price, 2),
                "entry_price": round(optimal_entry_price, 2),
                "optimal_entry_price": round(optimal_entry_price, 2),
                "best_buy_gap_pct": best_buy_gap_pct,
                "is_below_best_buy": is_below_best_buy,
                "entry_timing_status": entry_timing_status,
                "entry_type": entry_type,
                "breakout_watch_status": (
                    "CONFIRMED_BREAKOUT"
                    if entry_type == "BREAKOUT_CONFIRMATION" and current_price >= optimal_entry_price and rvol >= 1.3
                    else ("WATCHING_BREAKOUT" if entry_type == "BREAKOUT_CONFIRMATION" else None)
                ),
                "entry_zone": entry_zone,
                "entry_advice": entry_advice,
                "stop_loss": round(stop_loss, 2),
                "target_price": round(target, 2),
                "target_1": round(t1, 2),
                "target_2": round(t2, 2),
                "target_3": round(t3, 2),
                "risk_amount": round(risk_amount, 2),
                "expected_gain_pct": round(gain_pct, 2),
                "risk_pct": round(risk_pct, 2),
                "reward_to_risk": rr_val,
                "cmp_gain_pct": cmp_gain_pct,
                "cmp_risk_pct": cmp_risk_pct,
                "optimal_expected_gain_pct": round(gain_pct, 2),
                "optimal_reward_to_risk": rr_val,
                "estimated_hold_time": hold_time,
                "targets": targets_breakdown,
                "volume_profile_poc": committee["poc"],
                "anchored_vwap_20": committee["avwap_20"],
            }

            risk_final = QuantCommittee.finalize_risk_and_expectancy(
                trade_plan=trade_plan_payload,
                action=action,
                cap_segment=cap_segment,
                calibrated_win_prob=float(committee["calibrated_win_prob"]),
                best_buy_reach_prob=float(committee["best_buy_reach_prob"]),
                cost_pct=float(committee["cost_pct"]),
            )
            min_ev_req = max(
                float(committee.get("min_ev_pct_buy", 2.5)),
                float((regime_ctx or {}).get("min_ev_floor") or 0.0),
            )
            min_win_req = float(committee.get("min_calibrated_win_prob", 0.54))
            min_rr_req = max(2.2, float((regime_ctx or {}).get("min_rr_floor") or 0.0))

            from backend.services.market_funnel import classify_best_buy_eligibility

            if action in ("BUY", "SELL") and not risk_final["physics_ok"]:
                action = "HOLD"
                entry_type = "WAIT_VETOED"
                buy_veto_reason = f"Physics Invariant Guard -> HOLD ({risk_final['physics_err']})"
                entry_advice = f"{buy_veto_reason} Support ₹{stop_loss:.2f}, Target ₹{target:.2f}."
                trade_plan_payload["entry_type"] = entry_type
                trade_plan_payload["entry_zone"] = f"Setup Vetoed -> HOLD (Support ₹{stop_loss:.2f})"
                trade_plan_payload["entry_advice"] = entry_advice
            elif action == "BUY" and float(committee["calibrated_win_prob"]) < min_win_req:
                action = "HOLD"
                entry_type = "WAIT_VETOED"
                buy_veto_reason = f"Profit-Quality Gate -> HOLD: Win Prob {committee['calibrated_win_prob']*100:.0f}% < {min_win_req*100:.0f}% floor."
                entry_advice = f"{buy_veto_reason} Support ₹{stop_loss:.2f}, Target ₹{target:.2f}."
                trade_plan_payload["entry_type"] = entry_type
                trade_plan_payload["entry_zone"] = f"Setup Vetoed -> HOLD (Await Win Prob >= {min_win_req*100:.0f}%)"
                trade_plan_payload["entry_advice"] = entry_advice
            elif action == "BUY" and rr_val < min_rr_req:
                action = "HOLD"
                entry_type = "WAIT_VETOED"
                buy_veto_reason = f"Risk-Reward Gate -> HOLD: R:R {rr_val:.2f}:1 < {min_rr_req:.1f}:1 minimum."
                entry_advice = f"{buy_veto_reason} Support ₹{stop_loss:.2f}, Target ₹{target:.2f}."
                trade_plan_payload["entry_type"] = entry_type
                trade_plan_payload["entry_zone"] = f"Setup Vetoed -> HOLD (Await R:R >= {min_rr_req:.1f}:1)"
                trade_plan_payload["entry_advice"] = entry_advice
            elif action == "BUY" and risk_final["expected_value_pct"] < min_ev_req:
                action = "HOLD"
                entry_type = "WAIT_VETOED"
                buy_veto_reason = f"Net Expected Value EV {risk_final['expected_value_pct']:+.2f}% < +{min_ev_req:.1f}% floor."
                entry_advice = f"Expectancy Gate -> HOLD: {buy_veto_reason} Support ₹{stop_loss:.2f}, Target ₹{target:.2f}."
                trade_plan_payload["entry_type"] = entry_type
                trade_plan_payload["entry_zone"] = f"Setup Vetoed -> HOLD (Await EV >= +{min_ev_req:.1f}%)"
                trade_plan_payload["entry_advice"] = entry_advice

            trade_plan_payload["expected_value_pct"] = risk_final["expected_value_pct"]
            trade_plan_payload["position_size_pct"] = risk_final["position_size_pct"]
            trade_plan_payload["calibrated_win_prob"] = committee["calibrated_win_prob"]
            trade_plan_payload["best_buy_reach_prob"] = risk_final["best_buy_reach_prob"]
            trade_plan_payload["t2_hit_prob_at_best_buy"] = committee["t2_hit_prob_at_best_buy"]

            if action == "BUY":
                bb_eval = classify_best_buy_eligibility(
                    current_price=current_price,
                    best_buy_price=optimal_entry_price,
                    target_price=target,
                    stop_loss=stop_loss,
                    entry_type=entry_type,
                    expected_value_pct=float(risk_final["expected_value_pct"]),
                    min_breakout_upside_pct=6.0 if cap_segment == "LARGE_CAP" else 7.5,
                    min_discount_upside_pct=4.5 if cap_segment == "LARGE_CAP" else 6.0,
                    strict_no_chase=True,
                )
                trade_plan_payload["best_buy_eligibility_mode"] = bb_eval.mode
                trade_plan_payload["best_buy_eligible"] = bb_eval.eligible
                trade_plan_payload["best_buy_eligibility_reason"] = bb_eval.reason
                if not bb_eval.eligible:
                    action = "HOLD"
                    entry_type = "WAIT_VETOED"
                    buy_veto_reason = f"No-Chase / Payoff Gate -> HOLD ({bb_eval.reason})"
                    entry_advice = f"{buy_veto_reason} Support ₹{stop_loss:.2f}, Target ₹{target:.2f}."
                    trade_plan_payload["entry_type"] = entry_type
                    trade_plan_payload["entry_zone"] = f"Setup Vetoed -> HOLD (Best Buy ₹{optimal_entry_price:.2f})"
                    trade_plan_payload["entry_advice"] = entry_advice
            else:
                trade_plan_payload["best_buy_eligibility_mode"] = "WAIT_HOLD" if action == "HOLD" else "SELL_SETUP"
                trade_plan_payload["best_buy_eligible"] = False
                trade_plan_payload["best_buy_eligibility_reason"] = buy_veto_reason or (
                    "Range-bound HOLD setup awaiting confirmation." if action == "HOLD" else "Bearish SELL setup."
                )

            high_profit_rank_score = round(
                min(24.0, max(0.0, gain_pct * 1.35))
                + min(12.0, max(0.0, cmp_gain_pct * 0.75))
                + min(14.0, max(0.0, rr_val * 4.2))
                + (total_score * 0.28)
                + (float(committee["t2_hit_prob_at_best_buy"]) * float(committee["best_buy_reach_prob"]) * 24.0)
                + max(0.0, min(14.0, risk_final["expected_value_pct"] * 1.8))
                + best_buy_discount_bonus,
                2,
            )

            if corp_meta.get("risk_note"):
                entry_advice = f"{entry_advice} [Event Note: {corp_meta['risk_note']}]"
                trade_plan_payload["entry_advice"] = entry_advice

            qualitative_summary = []
            if is_fast_growth:
                qualitative_summary.append(f"Fast Growth (Rev {rev_growth*100:+.0f}%, ROE {roe*100:.0f}%)")
            elif roe > 0.14 or roce > 0.12:
                qualitative_summary.append(f"Quality Fundamentals (ROE {roe*100:.0f}%, D/E {debt_eq:.2f})")
            cal_win_pct = round(committee["calibrated_win_prob"] * 100.0)
            qualitative_summary.append(f"Win Prob {cal_win_pct}% | EV {risk_final['expected_value_pct']:+.1f}%")
            if entry_timing_status == "PRE_BUY_APPROACHING":
                qualitative_summary.append(f"Pre-Buy Fill {committee['best_buy_reach_prob']*100:.0f}%")
            sentiment_lbl = nlp_result.get("overall_sentiment", "NEUTRAL")
            if sentiment_lbl != "NEUTRAL":
                qualitative_summary.append(f"News: {sentiment_lbl} ({nlp_compound:+.2f})")
            if corp_meta.get("badges"):
                qualitative_summary.extend(corp_meta["badges"][:2])

            result = {
                "symbol": symbol,
                "name": info.get("name", symbol),
                "sector": resolved_sec,
                "action": action,
                "buy_veto_reason": buy_veto_reason,
                "total_score": round(total_score, 1),
                "is_below_best_buy": is_below_best_buy,
                "best_buy_gap_pct": best_buy_gap_pct,
                "entry_timing_status": entry_timing_status,
                "expected_value_pct": risk_final["expected_value_pct"],
                "calibrated_win_prob": committee["calibrated_win_prob"],
                "best_buy_reach_prob": committee["best_buy_reach_prob"],
                "t2_hit_prob_at_best_buy": committee["t2_hit_prob_at_best_buy"],
                "position_size_pct": round(
                    float(risk_final["position_size_pct"]) * float((regime_ctx or {}).get("position_size_mult", 1.0) or 1.0),
                    2,
                ),
                "risk_normalized_capital_inr": round(
                    min(250_000.0, max(15_000.0, (100_000.0 * 0.01) / max(0.015, float(trade_plan_payload.get("risk_pct") or 3.0) / 100.0) * float((regime_ctx or {}).get("position_size_mult", 1.0) or 1.0))),
                    0,
                ),
                "high_profit_rank_score": high_profit_rank_score,
                "macro_regime": str((regime_ctx or {}).get("quant_regime") or market_regime),
                "sector_rrg_quadrant": sec_rrg_item.get("quadrant") if isinstance(sec_rrg_item, dict) else None,
                "delivery_value_z": deliv_val_z,
                "bulk_net_5d_rs": bulk_5d_rs,
                "surveillance_stage": surv_stage,
                "is_t2t": is_t2t_flag,
                "earnings_blackout": bool(earnings_check.get("in_blackout")),
                "next_earnings_date": earnings_check.get("earnings_date"),
                "qualitative_summary": qualitative_summary,
                "agent_committee": committee["agent_opinions"],
                "professional_advisory": committee.get("professional_advisory"),
                "corporate_action": corp_meta,
                "scores": {
                    "technical": round(tech_raw, 1),
                    "fundamental": round(fund_score, 1),
                    "sentiment": round(sentiment_score, 1)
                },
                "market_regime": market_regime,
                "market_defense_active": market_defense_active,
                "cap_segment": cap_segment,
                "is_fast_growth": is_fast_growth,
                "trade_plan": trade_plan_payload,
                "news_sentiment": sentiment_lbl,
                "chartist_summary": {
                    "swing_bias": chartist_info.get("swing_bias"),
                    "options_bias": chartist_info.get("options_bias"),
                    "channel_status": (chartist_info.get("channel") or {}).get("status"),
                    "top_pattern": (chartist_info.get("chart_patterns") or [{}])[0].get("label") if chartist_info.get("chart_patterns") else None,
                    "in_golden_pocket": (chartist_info.get("fibonacci") or {}).get("in_golden_pocket"),
                    "divergence": (chartist_info.get("divergences") or [{}])[0].get("type") if chartist_info.get("divergences") else None,
                } if chartist_info.get("available") else None,
                "ml_score": ai_res
            }
            
            # Dynamic market-hours cache (60s open, 1 hour closed)
            await cache_set(cache_key, result, ttl=get_dynamic_screener_ttl())
            return result
            
        except Exception as e:
            logger.error(f"Screener failed for {symbol}: {e}")
            import traceback
            logger.error(traceback.format_exc())
            return {
                "symbol": symbol,
                "name": symbol,
                "error": str(e),
                "action": "HOLD",
                "total_score": 0.0,
                "scores": {"technical": 0, "fundamental": 0, "sentiment": 0},
                "trade_plan": None,
                "news_sentiment": "NEUTRAL"
            }

screener_service = ScreenerService()
