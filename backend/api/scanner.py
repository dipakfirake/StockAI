"""Scanner API router — Phase 6."""

from fastapi import APIRouter, Depends, HTTPException
from backend.core.auth import get_current_user
from backend.services.market_data import market_data_service
from backend.services.indicators import indicator_service
from backend.data.ingestion.candle_ingestion import NSE_NIFTY50_SYMBOLS

router = APIRouter()

import asyncio

# Comprehensive mapping of NSE sectors to liquid constituent symbols
SECTOR_MAP = {
    "Nifty Bank": ["HDFCBANK.NS", "ICICIBANK.NS", "SBIN.NS", "AXISBANK.NS", "KOTAKBANK.NS", "INDUSINDBK.NS", "BANKBARODA.NS", "PNB.NS", "IDFCFIRSTB.NS", "FEDERALBNK.NS"],
    "Nifty IT": ["TCS.NS", "INFY.NS", "HCLTECH.NS", "WIPRO.NS", "TECHM.NS", "LTM.NS", "PERSISTENT.NS", "COFORGE.NS"],
    "Nifty Auto": ["TMPV.NS", "TMCV.NS", "M&M.NS", "MARUTI.NS", "BAJAJ-AUTO.NS", "EICHERMOT.NS", "HEROMOTOCO.NS", "TVSMOTOR.NS", "BHARATFORG.NS"],
    "Nifty FMCG": ["ITC.NS", "HINDUNILVR.NS", "NESTLEIND.NS", "BRITANNIA.NS", "TATACONSUM.NS", "DABUR.NS", "GODREJCP.NS", "MARICO.NS"],
    "Nifty Metal": ["TATASTEEL.NS", "JSWSTEEL.NS", "HINDALCO.NS", "VEDL.NS", "JINDALSTEL.NS", "NMDC.NS", "SAIL.NS", "NATIONALUM.NS"],
    "Nifty Pharma": ["SUNPHARMA.NS", "DRREDDY.NS", "CIPLA.NS", "DIVISLAB.NS", "LUPIN.NS", "APOLLOHOSP.NS", "AUROPHARMA.NS", "TORNTPHARM.NS"],
    "Nifty Realty": ["DLF.NS", "GODREJPROP.NS", "LODHA.NS", "OBEROIRLTY.NS", "PHOENIXLTD.NS", "BRIGADE.NS", "PRESTIGE.NS"],
    "Nifty Energy": ["RELIANCE.NS", "NTPC.NS", "POWERGRID.NS", "ONGC.NS", "BPCL.NS", "IOC.NS", "COALINDIA.NS", "TATAPOWER.NS", "ADANIGREEN.NS"],
}

_SCANNER_SEMAPHORE = asyncio.Semaphore(8)

async def evaluate_rule(symbol: str, rule: str) -> tuple[bool, str]:
    """Helper to evaluate a rule on a single symbol with concurrency throttling."""
    async with _SCANNER_SEMAPHORE:
        try:
            candles = await market_data_service.fetch_candles(symbol, "1d", limit=60)
            if len(candles) < 30:
                return False, ""
                
            indicators = indicator_service.compute_all(candles)
            price = indicators.get("close", 0.0)
            
            if rule == "EMA_BULLISH_CROSS":
                ema9 = indicators.get("ema_9")
                ema21 = indicators.get("ema_21")
                if ema9 and ema21 and ema9 > ema21:
                    return True, f"EMA9 ({ema9:.2f}) > EMA21 ({ema21:.2f})"

            elif rule == "EMA_BEARISH_CROSS":
                ema9 = indicators.get("ema_9")
                ema21 = indicators.get("ema_21")
                if ema9 and ema21 and ema9 < ema21:
                    return True, f"EMA9 ({ema9:.2f}) < EMA21 ({ema21:.2f})"
            
            elif rule == "MACD_BULLISH":
                macd = indicators.get("macd")
                if macd and macd.get("histogram") and macd["histogram"] > 0:
                    return True, f"MACD Hist positive (+{macd['histogram']:.2f})"
                    
            elif rule == "SUPERTREND_BUY":
                st = indicators.get("supertrend", {})
                if st.get("direction") == "up":
                    return True, "SuperTrend is Bullish (Trend: UP)"

            elif rule == "SUPERTREND_SELL":
                st = indicators.get("supertrend", {})
                if st.get("direction") == "down":
                    return True, "SuperTrend is Bearish (Trend: DOWN)"

            elif rule == "RSI_BULLISH_MOMENTUM":
                rsi = indicators.get("rsi_14")
                if rsi and 50 <= rsi <= 70:
                    return True, f"Bullish Momentum Zone (RSI {rsi:.1f})"

            elif rule == "PRICE_ABOVE_200SMA":
                sma200 = indicators.get("sma_200")
                if price and sma200 and price > sma200:
                    return True, f"Price (₹{price:.2f}) above 200 SMA (₹{sma200:.2f})"

            elif rule == "RSI_OVERSOLD":
                rsi = indicators.get("rsi_14")
                if rsi and rsi < 30:
                    return True, f"Oversold Reversal (RSI {rsi:.1f})"
            
            elif rule == "RSI_OVERBOUGHT":
                rsi = indicators.get("rsi_14")
                if rsi and rsi > 70:
                    return True, f"Overbought Breakout (RSI {rsi:.1f})"
                    
            elif rule == "BB_SQUEEZE":
                bb = indicators.get("bb", {})
                upper = bb.get("upper")
                lower = bb.get("lower")
                if upper and lower and lower > 0:
                    bandwidth = (upper - lower) / lower * 100
                    if bandwidth < 8.0:
                        return True, f"BB Bandwidth Squeezed ({bandwidth:.2f}%)"

            return False, ""
        except Exception:
            return False, ""


@router.get("/nifty50")
async def scan_nifty50(
    rule: str = "EMA_BULLISH_CROSS",
    current_user=Depends(get_current_user)
):
    """
    Scan Nifty 50 stocks concurrently for a specific rule match.
    """
    scan_list = NSE_NIFTY50_SYMBOLS
    tasks = [evaluate_rule(sym, rule) for sym in scan_list]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    
    matches = []
    for sym, res in zip(scan_list, results):
        if isinstance(res, tuple) and res[0]:
            matches.append({
                "symbol": sym,
                "rule": rule,
                "detail": res[1]
            })

    return {"rule": rule, "matches": matches, "total_scanned": len(scan_list)}


@router.get("/sector/{sector_name}")
async def scan_sector(
    sector_name: str,
    rule: str = "EMA_BULLISH_CROSS",
    current_user=Depends(get_current_user)
):
    """
    Scan a specific sector concurrently for a rule match.
    """
    if sector_name not in SECTOR_MAP:
        raise HTTPException(status_code=400, detail=f"Unsupported sector. Available: {list(SECTOR_MAP.keys())}")

    scan_list = SECTOR_MAP[sector_name]
    tasks = [evaluate_rule(sym, rule) for sym in scan_list]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    
    matches = []
    for sym, res in zip(scan_list, results):
        if isinstance(res, tuple) and res[0]:
            matches.append({
                "symbol": sym,
                "rule": rule,
                "detail": res[1]
            })

    return {"rule": rule, "sector": sector_name, "matches": matches, "total_scanned": len(scan_list)}


from pydantic import BaseModel
from typing import List, Union

class ScanCondition(BaseModel):
    indicator: str
    operator: str
    value: Union[float, str]

class CustomScanRequest(BaseModel):
    universe: str
    timeframe: str = "1d"
    conditions: List[ScanCondition]

async def _eval_custom_symbol(symbol: str, timeframe: str, conditions: List[ScanCondition]):
    try:
        candles = await market_data_service.fetch_candles(symbol, timeframe, limit=50)
        if len(candles) < 30:
            return None
        
        indicators = indicator_service.compute_all(candles)
        if not indicators:
            return None
        
        flat_inds = {}
        for k, v in indicators.items():
            if isinstance(v, dict):
                for sub_k, sub_v in v.items():
                    flat_inds[f"{k}_{sub_k}"] = sub_v
            else:
                flat_inds[k] = v

        matched_all = True
        details = []
        
        for cond in conditions:
            ind_val = flat_inds.get(cond.indicator)
            if ind_val is None:
                matched_all = False
                break
            
            try:
                if cond.operator == ">" and float(ind_val) > float(cond.value):
                    details.append(f"{cond.indicator} ({ind_val:.2f}) > {cond.value}")
                elif cond.operator == "<" and float(ind_val) < float(cond.value):
                    details.append(f"{cond.indicator} ({ind_val:.2f}) < {cond.value}")
                elif cond.operator == "==" and str(ind_val) == str(cond.value):
                    details.append(f"{cond.indicator} ({ind_val}) == {cond.value}")
                else:
                    matched_all = False
                    break
            except (ValueError, TypeError):
                matched_all = False
                break
                
        if matched_all:
            return {
                "symbol": symbol,
                "detail": " AND ".join(details)
            }
        return None
    except Exception:
        return None

@router.post("/custom")
async def scan_custom(
    request: CustomScanRequest,
    current_user=Depends(get_current_user)
):
    """
    Scan a universe using custom rules concurrently.
    """
    scan_list = NSE_NIFTY50_SYMBOLS
    if request.universe in SECTOR_MAP:
        scan_list = SECTOR_MAP[request.universe]

    tasks = [_eval_custom_symbol(sym, request.timeframe, request.conditions) for sym in scan_list]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    matches = [r for r in results if r is not None and not isinstance(r, Exception)]
            
    return {"universe": request.universe, "matches": matches, "total_scanned": len(scan_list)}

from backend.services.institutional_hunter import smc_engine

@router.get("/institutional")
async def get_institutional_zones(
    current_user=Depends(get_current_user)
):
    """
    Returns the daily pre-calculated Institutional Liquidity Zones (FVG / SMC).
    If the watchlist is empty (e.g. system just booted), it calculates it on-the-fly.
    """
    zones = smc_engine.get_watchlist()
    if not zones:
        # Generate on the fly for the top liquid stocks
        liquid_universe = ["RELIANCE.NS", "TCS.NS", "HDFCBANK.NS", "INFY.NS", "ICICIBANK.NS", "SBIN.NS"]
        zones = await smc_engine.generate_daily_watchlist(liquid_universe)
        
    return {"status": "success", "zones": zones}


@router.get("/intraday")
async def scan_intraday_category(
    limit: int = 12,
    current_user=Depends(get_current_user),
):
    """
    Category #2 Intraday Dual-Regime Scanner (`TREND_BURST` vs `STEADY_REVERSION`).
    Uses 1 batched bulk quote call across top liquid equities, then fetches bounded
    15m bars (<= 12 symbols) respecting Fyers/Yahoo free-tier rate limits cleanly.
    """
    from backend.services.ml.intraday_engine import INTRADAY_ELIGIBLE_UNIVERSE, intraday_engine
    from backend.core.executors import run_in_ml_executor

    capped = max(1, min(int(limit or 12), 12))
    universe = INTRADAY_ELIGIBLE_UNIVERSE[:35]
    quotes = await market_data_service.fetch_quotes_bulk(universe)

    # Prioritize liquid movers with meaningful intraday range / momentum before fetching 15m bars
    ranked = sorted(
        universe,
        key=lambda s: abs(float((quotes.get(s) or {}).get("change_pct") or 0.0)),
        reverse=True,
    )[:capped]

    sem = asyncio.Semaphore(4)

    async def _eval_one(sym: str):
        async with sem:
            try:
                bars = await asyncio.wait_for(market_data_service.fetch_candles(sym, "15m", limit=70), timeout=12.0)
                return await run_in_ml_executor(intraday_engine.analyze_intraday_symbol, sym, bars or [])
            except Exception:
                return None

    raw = await asyncio.gather(*[_eval_one(s) for s in ranked], return_exceptions=True)
    items = [r for r in raw if isinstance(r, dict)]
    items.sort(key=lambda x: (x["action"] != "HOLD", x["confidence"]), reverse=True)
    session_mode = items[0].get("session_mode", "NEXT_SESSION_PREP") if items else "NEXT_SESSION_PREP"

    return {
        "category": "INTRADAY",
        "session_mode": session_mode,
        "universe_checked": len(universe),
        "scanned": len(ranked),
        "items": items,
        "buy_picks": [x for x in items if x["action"] == "BUY"],
        "sell_picks": [x for x in items if x["action"] == "SELL"],
    }


def _days_to_monthly_expiry() -> int:
    """Compute holiday-shifted remaining calendar days (1..30) to NSE monthly expiry (`U-142`)."""
    from backend.services.expiry_calendar import compute_expiry_schedule
    return max(1, min(30, int(compute_expiry_schedule("NIFTY")["dte_monthly"])))


@router.get("/futures")
async def scan_futures_category(
    limit: int = 12,
    current_user=Depends(get_current_user),
):
    """
    Category #3 Futures Scanner (`INDEX_FUTURES` vs `STOCK_FUTURES`).
    Uses 1 batched bulk quote call across F&O underlyings, then bounded daily candle enrichment.
    """
    from backend.services.futures_engine import (
        INDEX_FUTURES_UNIVERSE,
        STOCK_FUTURES_UNIVERSE,
        futures_engine,
    )
    from backend.core.executors import run_in_ml_executor

    capped = max(1, min(int(limit or 12), 14))
    universe = INDEX_FUTURES_UNIVERSE[:2] + STOCK_FUTURES_UNIVERSE[:24]
    quotes = await market_data_service.fetch_quotes_bulk(list(dict.fromkeys([*universe, "^INDIAVIX"])))
    vix_q = quotes.get("^INDIAVIX") if isinstance(quotes, dict) else None
    vix_val = float((vix_q or {}).get("price") or 15.0)
    dte = _days_to_monthly_expiry()

    picked = sorted(
        universe,
        key=lambda s: (s.startswith("^"), abs(float((quotes.get(s) or {}).get("change_pct") or 0.0))),
        reverse=True,
    )[:capped]

    local_daily: dict[str, list[dict]] = {}
    fut_db_ctx: dict[str, dict] = {}
    try:
        from backend.data.ingestion.bhavcopy_service import bhavcopy_service
        from backend.core.database import AsyncSessionLocal
        local_daily = await asyncio.wait_for(
            bhavcopy_service.prefetch_local_daily_candles(picked, min_bars=60, max_stale_days=5),
            timeout=2.5,
        )
        import os as _os
        if not _os.getenv("PYTEST_CURRENT_TEST"):
            async with AsyncSessionLocal() as _fdb:
                fut_db_ctx = await asyncio.wait_for(
                    bhavcopy_service.get_futures_db_context(_fdb, picked),
                    timeout=2.0,
                )
    except Exception:
        local_daily = {}
        fut_db_ctx = {}

    sem = asyncio.Semaphore(4)

    async def _eval_fut(sym: str):
        async with sem:
            try:
                bars = local_daily.get(sym)
                if not bars:
                    bars = await asyncio.wait_for(market_data_service.fetch_candles(sym, "1d", limit=90), timeout=12.0)
                q = quotes.get(sym) or {}
                fctx = fut_db_ctx.get(sym) or {}
                return await run_in_ml_executor(
                    lambda: futures_engine.analyze_futures_contract(
                        symbol=sym,
                        candles=bars or [],
                        spot_price=float(q.get("price") or 0.0) or None,
                        futures_price=fctx.get("futures_price"),
                        days_to_expiry=dte,
                        near_oi=fctx.get("near_oi"),
                        next_oi=fctx.get("next_oi"),
                        oi_change_pct=float(fctx.get("oi_change_pct") or 0.0),
                        oi_3d_pct=fctx.get("oi_3d_pct"),
                        oi_5d_pct=fctx.get("oi_5d_pct"),
                        oi_intensity_ratio=fctx.get("oi_intensity_ratio"),
                        rollover_spread=fctx.get("rollover_spread"),
                        mwpl_used_pct=float(fctx.get("mwpl_used_pct") or 0.0),
                        vix_level=vix_val,
                    )
                )
            except Exception:
                return None

    raw = await asyncio.gather(*[_eval_fut(s) for s in picked], return_exceptions=True)
    items = [r for r in raw if isinstance(r, dict)]
    items.sort(key=lambda x: (x["action"] != "HOLD", x["confidence"]), reverse=True)
    return {
        "category": "FUTURES",
        "universe_checked": len(universe),
        "scanned": len(picked),
        "items": items,
        "buy_picks": [x for x in items if x["action"] == "BUY"],
        "sell_picks": [x for x in items if x["action"] == "SELL"],
    }


@router.get("/options")
async def scan_options_category(
    limit: int = 10,
    current_user=Depends(get_current_user),
):
    """
    Category #4 Dedicated Options Scanner (`CALL_CE` / `PUT_PE` / `VOLATILITY_REGIME`).
    Runs 1 batched quote fetch across ~F&O universe, then bounded daily volatility + Black-Scholes PoP analysis.
    """
    from backend.services.options_intelligence import OPTION_ELIGIBLE_UNIVERSE, options_intelligence
    from backend.core.executors import run_in_ml_executor

    capped = max(1, min(int(limit or 10), 12))
    universe = OPTION_ELIGIBLE_UNIVERSE[:26]
    quotes = await market_data_service.fetch_quotes_bulk(list(dict.fromkeys([*universe, "^INDIAVIX"])))
    vix_q = quotes.get("^INDIAVIX") if isinstance(quotes, dict) else None
    vix_val = float((vix_q or {}).get("price") or 14.5)

    picked = sorted(
        universe,
        key=lambda s: (s.startswith("^"), abs(float((quotes.get(s) or {}).get("change_pct") or 0.0))),
        reverse=True,
    )[:capped]

    local_daily: dict[str, list[dict]] = {}
    try:
        from backend.data.ingestion.bhavcopy_service import bhavcopy_service
        local_daily = await asyncio.wait_for(
            bhavcopy_service.prefetch_local_daily_candles(picked, min_bars=60, max_stale_days=5),
            timeout=2.5,
        )
    except Exception:
        local_daily = {}

    sem = asyncio.Semaphore(4)

    async def _eval_opt(sym: str):
        async with sem:
            try:
                bars = local_daily.get(sym)
                if not bars:
                    bars = await asyncio.wait_for(market_data_service.fetch_candles(sym, "1d", limit=90), timeout=12.0)
                q = quotes.get(sym) or {}
                spot = float(q.get("price") or (bars[-1].get("close") if bars else 0.0) or 0.0)
                if spot <= 0:
                    return None
                return await run_in_ml_executor(
                    lambda: options_intelligence.analyze_option_setup(
                        symbol=sym,
                        spot_price=spot,
                        candles=bars or [],
                        vix_level=vix_val,
                    )
                )
            except Exception:
                return None

    raw = await asyncio.gather(*[_eval_opt(s) for s in picked], return_exceptions=True)
    items = [r for r in raw if isinstance(r, dict)]
    items.sort(key=lambda x: (not x["verdict"].startswith("NO_TRADE"), x["verdict"] not in ("NEUTRAL",), x["pop_net_theta_pct"]), reverse=True)
    return {
        "category": "OPTIONS",
        "universe_checked": len(universe),
        "scanned": len(picked),
        "vix_level": round(vix_val, 2),
        "items": items,
        "call_ce_picks": [x for x in items if x["verdict"] == "CALL_CE"],
        "put_pe_picks": [x for x in items if x["verdict"] == "PUT_PE"],
    }
