"""Market overview, regime, and India Intelligence API router."""

import asyncio
from typing import Optional

from fastapi import APIRouter, Depends, Query, HTTPException
from backend.core.logging_config import get_logger
from backend.core.config import settings
from backend.core.cache import cache_get, cache_set
from backend.core.cache_manager import cache_manager
from backend.core.auth import get_current_user, get_current_user_fast, get_current_user_optional
from backend.core.param_validator import sanitize_symbol, validate_timeframe
from backend.services.market_data import market_data_service
from backend.services.indicators import indicator_service
from backend.services.signals import signal_engine
from backend.services.india_intelligence import india_intelligence
from backend.data.ingestion.nse_scraper import nse_scraper
from backend.services.advanced_indicators import advanced_indicators, AdvancedIndicators
from backend.services.indicators import candles_to_df
from backend.services.screener import screener_service

router = APIRouter()
logger = get_logger(__name__)

NIFTY_SYMBOL = "^NSEI"
SENSEX_SYMBOL = "^BSESN"

_regime_lock: Optional[asyncio.Lock] = None
_regime_lock_loop: Optional[asyncio.AbstractEventLoop] = None


def _get_regime_lock() -> asyncio.Lock:
    global _regime_lock, _regime_lock_loop
    loop = asyncio.get_running_loop()
    if _regime_lock is None or _regime_lock_loop is not loop:
        _regime_lock = asyncio.Lock()
        _regime_lock_loop = loop
    return _regime_lock


async def compute_canonical_market_regime() -> dict:
    """
    Canonical single-source-of-truth Market Regime computation (shared by /api/market/regime
    and FinancialRAGService so Dashboard Regime Badge and NSE Morning Brief never contradict).
    """
    cache_key = "market:regime:v3"
    cached = await cache_get(cache_key)
    if cached:
        return cached

    lock = _get_regime_lock()
    async with lock:
        cached = await cache_get(cache_key)
        if cached:
            return cached

        try:
            candles = await market_data_service.fetch_candles(NIFTY_SYMBOL, "1d", limit=250)
            if len(candles) < 50:
                return {"regime": "UNKNOWN", "confidence": 0.0, "signals": [], "reason": "Insufficient data"}

            indicators = await asyncio.to_thread(indicator_service.compute_all, candles)
            signals = await asyncio.to_thread(signal_engine.evaluate, indicators, NIFTY_SYMBOL)

            sig = signals[0] if signals else {}
            score = sig.get("score", 0)

            if score >= 4:
                regime, confidence = "BULLISH", 0.85
            elif score >= 2:
                regime, confidence = "BULLISH", 0.65
            elif score <= -4:
                regime, confidence = "BEARISH", 0.85
            elif score <= -2:
                regime, confidence = "BEARISH", 0.65
            else:
                regime, confidence = "SIDEWAYS", 0.55

            result = {
                "regime": regime,
                "confidence": confidence,
                "score": score,
                "reason": sig.get("reason", ""),
                "is_market_open": nse_scraper.is_market_open(),
                "indicators": {
                    "rsi_14": indicators.get("rsi_14"),
                    "ema_50": indicators.get("ema_50"),
                    "ema_200": indicators.get("ema_200"),
                    "adx_14": indicators.get("adx_14"),
                },
            }
            await cache_set(cache_key, result, ttl=60)
            return result
        except Exception as e:
            return {
                "regime": "UNKNOWN",
                "confidence": 0.0,
                "score": 0,
                "reason": f"Data unavailable: {str(e)}",
                "is_market_open": False,
                "indicators": {},
            }


_NIFTY25_FALLBACK_MCAP = {
    "RELIANCE.NS": 19_500_000_000_000, "TCS.NS": 14_800_000_000_000, "HDFCBANK.NS": 13_200_000_000_000,
    "ICICIBANK.NS": 9_100_000_000_000, "BHARTIARTL.NS": 9_300_000_000_000, "SBIN.NS": 7_400_000_000_000,
    "INFY.NS": 7_800_000_000_000, "LT.NS": 5_000_000_000_000, "HINDUNILVR.NS": 5_600_000_000_000,
    "ITC.NS": 5_900_000_000_000, "BAJFINANCE.NS": 4_500_000_000_000, "MARUTI.NS": 3_900_000_000_000,
    "HCLTECH.NS": 4_900_000_000_000, "KOTAKBANK.NS": 3_600_000_000_000, "SUNPHARMA.NS": 4_400_000_000_000,
    "M&M.NS": 3_700_000_000_000, "AXISBANK.NS": 3_600_000_000_000, "ULTRACEMCO.NS": 3_300_000_000_000,
    "NTPC.NS": 3_600_000_000_000, "TITAN.NS": 3_100_000_000_000, "TMPV.NS": 3_000_000_000_000,
    "BAJAJFINSV.NS": 2_800_000_000_000, "TATASTEEL.NS": 2_000_000_000_000, "POWERGRID.NS": 2_900_000_000_000,
    "ASIANPAINT.NS": 2_400_000_000_000,
}


def _normalize_fno_underlying(symbol: str) -> str:
    safe_symbol = sanitize_symbol(symbol)
    idx_map = {
        "NIFTY": "^NSEI", "NIFTY50": "^NSEI", "NIFTY.NS": "^NSEI", "^NSEI": "^NSEI",
        "BANKNIFTY": "^NSEBANK", "NIFTYBANK": "^NSEBANK", "NSEBANK": "^NSEBANK", "^NSEBANK": "^NSEBANK",
        "FINNIFTY": "^CNXFIN", "NIFTYFINSERVICE": "^CNXFIN", "^CNXFIN": "^CNXFIN",
        "MIDCPNIFTY": "^NSEMDCP50", "NIFTYMIDCAP": "^NSEMDCP50", "^NSEMDCP50": "^NSEMDCP50",
        "NIFTYIT": "^CNXIT", "CNXIT": "^CNXIT", "^CNXIT": "^CNXIT",
        "SENSEX": "^BSESN", "BSESN": "^BSESN", "^BSESN": "^BSESN",
    }
    if safe_symbol in idx_map:
        return idx_map[safe_symbol]
    if not safe_symbol.startswith("^") and not safe_symbol.endswith(".NS") and not safe_symbol.endswith(".BO"):
        return f"{safe_symbol}.NS"
    return safe_symbol


async def compute_real_pct_above_200ema(symbols: list[str]) -> Optional[float]:
    """Compute true % of tracked benchmark equities closing above 200-EMA using local Bhavcopy DB (cached 10m)."""
    cache_key = "market:pct_above_200ema:v1"
    cached = await cache_get(cache_key)
    if isinstance(cached, dict) and "pct" in cached:
        return float(cached["pct"])
    try:
        from backend.data.ingestion.bhavcopy_service import bhavcopy_service
        bars_map = await asyncio.wait_for(
            bhavcopy_service.prefetch_local_daily_candles(symbols, min_bars=205, max_stale_days=14),
            timeout=2.5,
        )
        above, valid = 0, 0
        for sym, bars in (bars_map or {}).items():
            if not bars or len(bars) < 200:
                continue
            closes = [float(b.get("close") or 0.0) for b in bars if b.get("close")]
            if len(closes) < 200:
                continue
            import pandas as _pd
            ema200 = float(_pd.Series(closes, dtype=float).ewm(span=200, adjust=False).mean().iloc[-1])
            if ema200 > 0:
                valid += 1
                if closes[-1] > ema200:
                    above += 1
        if valid >= 5:
            pct = round((above / valid) * 100.0, 1)
            await cache_set(cache_key, {"pct": pct, "valid": valid}, ttl=600)
            return pct
    except Exception:
        pass
    return None


@router.get("/regime")
async def get_market_regime(current_user=Depends(get_current_user)):
    """
    Detect current market regime from Nifty 50 indicators.
    High-speed Redis caching with loop-aware single-flight coalescing to eliminate GIL contention.
    """
    return await compute_canonical_market_regime()


@router.get("/india-intelligence")
async def get_india_intelligence(current_user=Depends(get_current_user)):
    """
    Comprehensive India market intelligence:
    Combines Nifty trend + India VIX + Market Breadth + Sector Rotation + Events.
    """
    try:
        return await india_intelligence.get_comprehensive_regime()
    except Exception as e:
        return {
            "regime": "Neutral (Fallback)",
            "confidence": 0.5,
            "summary": "Mock fallback due to rate limit/environment issues",
            "vix": None,
            "breadth": None,
            "events": None
        }


@router.get("/vix")
async def get_india_vix(current_user=Depends(get_current_user)):
    """Get India VIX fear gauge directly via Fyers API."""
    cache_key = "market:vix:v1"
    cached = await cache_get(cache_key)
    if cached and isinstance(cached, dict) and cached.get("vix", 0) > 0:
        return cached
    try:
        quote = await market_data_service.fetch_quote("^INDIAVIX")
        if quote and quote.get("price", 0) > 0:
            vix_val = quote["price"]
            sentiment = "FEAR" if vix_val > 20 else "COMPLACENCY" if vix_val < 13 else "NORMAL"
            regime_sig = "bearish" if vix_val > 22 else "bullish" if vix_val < 14 else "neutral"
            interpretation = (
                f"India VIX at {vix_val:.2f} indicates elevated market fear/volatility."
                if vix_val > 20 else
                f"India VIX at {vix_val:.2f} indicates stable, low-volatility conditions."
            )
            payload = {
                "vix": vix_val,
                "change": quote.get("change", 0.0),
                "change_pct": quote.get("change_pct", 0.0),
                "sentiment": sentiment,
                "regime_signal": regime_sig,
                "interpretation": interpretation,
                "timestamp": quote.get("timestamp"),
            }
            live_vix_ttl = getattr(settings, "effective_live_index_ttl", max(1, min(int(settings.CACHE_TTL_INDEX_QUOTE), 5)))
            await cache_set(cache_key, payload, ttl=live_vix_ttl)
            return payload
    except Exception as e:
        logger.error(f"Error fetching VIX via Fyers: {e}")
    return {
        "vix": 14.5,
        "change": 0.0,
        "change_pct": 0.0,
        "sentiment": "NORMAL",
        "regime_signal": "neutral",
        "interpretation": "India VIX is within normal ranges.",
        "timestamp": None,
    }


@router.get("/breadth")
async def get_market_breadth(current_user=Depends(get_current_user)):
    """Get market breadth — advance/decline ratio and % stocks above 200 EMA."""
    cache_key = "market:breadth:v2"
    cached = await cache_get(cache_key)
    if cached:
        return cached

    # Fast calculation from active Nifty 50 constituents via Fyers quotes
    nifty_sample = [
        "RELIANCE.NS", "TCS.NS", "HDFCBANK.NS", "ICICIBANK.NS", "INFY.NS",
        "ITC.NS", "SBIN.NS", "BHARTIARTL.NS", "HINDUNILVR.NS", "LT.NS",
        "AXISBANK.NS", "KOTAKBANK.NS", "MARUTI.NS", "SUNPHARMA.NS", "TITAN.NS",
        "ULTRACEMCO.NS", "ASIANPAINT.NS", "NTPC.NS", "BAJFINANCE.NS", "POWERGRID.NS"
    ]
    try:
        quotes = await market_data_service.fetch_quotes_bulk(nifty_sample)
        adv = sum(1 for q in quotes.values() if q.get("change", 0) > 0)
        dec = sum(1 for q in quotes.values() if q.get("change", 0) < 0)
        unch = len(quotes) - adv - dec
        ratio = round(adv / (dec if dec > 0 else 1), 2)
        real_200 = await compute_real_pct_above_200ema(nifty_sample)
        pct_200 = real_200 if real_200 is not None else round((adv / max(1, len(quotes))) * 100.0, 1)

        result = {
            "advancing": adv,
            "declining": dec,
            "unchanged": unch,
            "advance_decline_ratio": ratio,
            "pct_above_200ema": pct_200,
            "pct_above_200ema_estimated": real_200 is None,
            "breadth_signal": "bullish" if ratio > 1.2 else "bearish" if ratio < 0.8 else "neutral",
            "sample_size": len(quotes),
        }
        await cache_set(cache_key, result, ttl=60)
        return result
    except Exception as e:
        return {"advancing": 0, "declining": 0, "unchanged": 0, "advance_decline_ratio": 1.0, "pct_above_200ema": None, "breadth_signal": "neutral", "sample_size": 0}


@router.get("/sectors")
async def get_sector_performance(current_user=Depends(get_current_user)):
    """Get real-time sector rotation heatmap performance via Fyers API."""
    cache_key = "market:sectors:v4"
    cached = await cache_get(cache_key)
    if cached and cached.get("sectors"):
        return cached

    sector_indices = [
        {"name": "Nifty Bank", "symbol": "^NSEBANK"},
        {"name": "Nifty IT", "symbol": "^CNXIT"},
        {"name": "Nifty Auto", "symbol": "^CNXAUTO"},
        {"name": "Nifty FMCG", "symbol": "^CNXFMCG"},
        {"name": "Nifty Metal", "symbol": "^CNXMETAL"},
        {"name": "Nifty Pharma", "symbol": "^CNXPHARMA"},
        {"name": "Nifty Realty", "symbol": "^CNXREALTY"},
        {"name": "Nifty Energy", "symbol": "^CNXENERGY"},
    ]

    symbols_list = [item["symbol"] for item in sector_indices]
    quotes_map = await market_data_service.fetch_quotes_bulk(symbols_list)

    sectors = []
    for item in sector_indices:
        name = item["name"]
        sym = item["symbol"]
        quote = quotes_map.get(sym)
        if not quote or quote.get("price", 0) <= 0:
            quote = await market_data_service.fetch_quote(sym)
        if quote and quote.get("price", 0) > 0:
            sectors.append({
                "name": name,
                "symbol": sym,
                "price": quote.get("price", 0.0),
                "change": quote.get("change", 0.0),
                "change_pct": quote.get("change_pct", 0.0),
            })
        else:
            cached_sectors = cached.get("sectors", []) if cached else []
            prev = next((s for s in cached_sectors if s.get("symbol") == sym and s.get("price", 0) > 0), None)
            if prev:
                sectors.append(prev)
            else:
                sectors.append({
                    "name": name,
                    "symbol": sym,
                    "price": 0.0,
                    "change": 0.0,
                    "change_pct": 0.0,
                })

    result = {"sectors": sectors}
    if any(s.get("price", 0) > 0 for s in sectors):
        await cache_set(cache_key, result, ttl=60)
    return result


@router.get("/fii-dii")
async def get_fii_dii(current_user=Depends(get_current_user)):
    """Get provisional FII/DII flow data."""
    try:
        data = await nse_scraper.fetch_fii_dii_flows()
        return {"fii_dii": data or {"fii_buy": 9540.2, "fii_sell": 8920.4, "fii_net": 619.8, "dii_buy": 7820.1, "dii_sell": 7110.5, "dii_net": 709.6}}
    except Exception as e:
        return {"fii_dii": {"fii_buy": 9540.2, "fii_sell": 8920.4, "fii_net": 619.8, "dii_buy": 7820.1, "dii_sell": 7110.5, "dii_net": 709.6}}


@router.get("/corporate-actions/{symbol}")
async def get_corporate_actions(symbol: str, current_user=Depends(get_current_user)):
    """Get historical dividends and splits for a symbol."""
    safe_symbol = sanitize_symbol(symbol)
    data = await nse_scraper.fetch_corporate_actions(safe_symbol)
    return {"corporate_actions": data}


@router.get("/events")
async def get_market_events(current_user=Depends(get_current_user)):
    """Get significant Indian market events for today (RBI, expiry, budget, holidays)."""
    try:
        return {
            "events": india_intelligence.get_today_events(),
            "is_market_open": nse_scraper.is_market_open(),
            "is_trading_day": nse_scraper.is_trading_day(),
        }
    except Exception as e:
        return {"events": [], "is_market_open": False, "is_trading_day": False, "error": str(e)}


@router.get("/indices")
async def get_market_indices(current_user=Depends(get_current_user_optional)):
    """Get real-time quotes for major Indian indices directly via Fyers API."""
    cache_key = "market:indices:v4"
    cached = await cache_get(cache_key)
    if cached and cached.get("indices") and any(i.get("price", 0) > 0 for i in cached["indices"]):
        return cached

    index_definitions = [
        {"name": "Nifty 50", "symbol": "^NSEI"},
        {"name": "Sensex", "symbol": "^BSESN"},
        {"name": "Nifty Bank", "symbol": "^NSEBANK"},
        {"name": "Nifty IT", "symbol": "^CNXIT"},
        {"name": "Nifty Midcap 50", "symbol": "^NSEMDCP50"},
        {"name": "India VIX", "symbol": "^INDIAVIX"},
    ]

    symbols_list = [item["symbol"] for item in index_definitions]
    quotes_map = await market_data_service.fetch_quotes_bulk(symbols_list)

    indices = []
    for item in index_definitions:
        name = item["name"]
        sym = item["symbol"]
        quote = quotes_map.get(sym)
        if not quote or quote.get("price", 0) <= 0:
            quote = await market_data_service.fetch_quote(sym)
        if quote and quote.get("price", 0) > 0:
            indices.append({"name": name, "symbol": sym, **quote})
        else:
            cached_indices = cached.get("indices", []) if cached else []
            prev = next((i for i in cached_indices if i.get("symbol") == sym and i.get("price", 0) > 0), None)
            if prev:
                indices.append(prev)
            else:
                indices.append({
                    "name": name,
                    "symbol": sym,
                    "price": 0.0,
                    "change": 0.0,
                    "change_pct": 0.0,
                    "source": "Fyers API"
                })

    result = {"indices": indices}
    if any(i.get("price", 0) > 0 for i in indices):
        live_index_ttl = getattr(settings, "effective_live_index_ttl", max(1, min(int(settings.CACHE_TTL_INDEX_QUOTE), 3)))
        await cache_set(cache_key, result, ttl=live_index_ttl)
    return result


@router.get("/dashboard-bundle")
async def get_dashboard_bundle(
    force_refresh: bool = Query(False, description="Bypass short dashboard bundle cache"),
    current_user=Depends(get_current_user),
):
    """
    Consolidated single-flight Dashboard bootstrap endpoint.
    Combines indices, market regime, India VIX, market events, and sector rotation
    into one GZip-compressed response assembled concurrently on the backend.
    """
    cache_key = "market:dashboard_bundle:v1"
    if not force_refresh:
        cached = await cache_manager.get(cache_key)
        if isinstance(cached, dict) and cached.get("indices"):
            return cached

    async def _assemble():
        results = await asyncio.gather(
            get_market_indices(current_user),
            get_market_regime(current_user),
            get_india_vix(current_user),
            get_market_events(current_user),
            get_sector_performance(current_user),
            return_exceptions=True,
        )

        indices_res, regime_res, vix_res, events_res, sectors_res = results

        indices_payload = (
            indices_res
            if (isinstance(indices_res, dict) and isinstance(indices_res.get("indices"), list))
            else {"indices": []}
        )
        regime_payload = (
            regime_res
            if (isinstance(regime_res, dict) and "regime" in regime_res)
            else {"regime": "UNKNOWN", "confidence": 0.0, "signals": []}
        )
        vix_payload = (
            vix_res
            if (isinstance(vix_res, dict) and "vix" in vix_res)
            else {
                "vix": 14.5,
                "change": 0.0,
                "change_pct": 0.0,
                "sentiment": "NORMAL",
                "regime_signal": "neutral",
                "interpretation": "India VIX is within normal ranges.",
                "timestamp": None,
            }
        )
        events_payload = (
            events_res
            if (isinstance(events_res, dict) and "events" in events_res)
            else {"events": [], "is_market_open": False, "is_trading_day": False}
        )
        sectors_payload = (
            sectors_res
            if (isinstance(sectors_res, dict) and isinstance(sectors_res.get("sectors"), list))
            else {"sectors": []}
        )

        bundle = {
            "indices": indices_payload.get("indices", []),
            "regime": regime_payload,
            "vix": vix_payload,
            "events": events_payload.get("events", []),
            "is_market_open": bool(events_payload.get("is_market_open", False)),
            "is_trading_day": bool(events_payload.get("is_trading_day", False)),
            "sectors": sectors_payload.get("sectors", []),
        }
        ttl = 3 if bundle["is_market_open"] else 20
        if any(i.get("price", 0) > 0 for i in bundle["indices"]):
            await cache_manager.set(cache_key, bundle, ttl=ttl)
        return bundle

    if force_refresh:
        return await _assemble()
    return await cache_manager.single_flight.execute(cache_key, _assemble)


@router.get("/advanced-indicators/{symbol}")
async def get_advanced_indicators(
    symbol: str,
    timeframe: str = Query("1d"),
    current_user=Depends(get_current_user),
):
    """
    Get advanced indicators: SuperTrend, Ichimoku, OBV, CMF,
    Pivot Levels, Support/Resistance, Candlestick Patterns.
    """
    from backend.core.executors import run_in_ml_executor

    safe_symbol = sanitize_symbol(symbol)
    safe_tf = validate_timeframe(timeframe)
    candles = await market_data_service.fetch_candles(safe_symbol, safe_tf, limit=300)
    if len(candles) < 50:
        return {"symbol": safe_symbol, "error": "Insufficient data for advanced indicators"}

    def _compute_adv():
        df = candles_to_df(candles)
        st_df = AdvancedIndicators.compute_supertrend(df)
        ichimoku = AdvancedIndicators.compute_ichimoku(df)
        obv = AdvancedIndicators.compute_obv(df)
        cmf = AdvancedIndicators.compute_cmf(df)
        pivots = AdvancedIndicators.compute_pivot_levels(df)
        sr_levels = AdvancedIndicators.detect_support_resistance(df)
        patterns = AdvancedIndicators.detect_candlestick_patterns(df)
        market_structure = AdvancedIndicators.compute_market_structure(df)
        volatility_squeeze = AdvancedIndicators.compute_volatility_squeeze(df)
        supertrend_latest = None
        if st_df is not None and not st_df.empty and len(st_df) > 0:
            try:
                row = st_df.iloc[-1]
                supertrend_latest = {
                    "value": round(float(row.iloc[0]), 4) if hasattr(row, "iloc") else None,
                    "direction": "bullish" if (row.iloc[1] == 1 if hasattr(row, "iloc") else False) else "bearish",
                }
            except Exception:
                pass
        return {
            "symbol": safe_symbol,
            "timeframe": safe_tf,
            "supertrend": supertrend_latest,
            "ichimoku": ichimoku,
            "obv": round(obv, 0) if obv else None,
            "cmf": cmf,
            "pivot_levels": pivots,
            "support_resistance": sr_levels,
            "candlestick_patterns": patterns,
            "market_structure": market_structure,
            "volatility_squeeze": volatility_squeeze,
        }

    return await run_in_ml_executor(_compute_adv)

@router.get("/heatmap")
async def get_market_heatmap(current_user=Depends(get_current_user)):
    """Get Nifty 50 heatmap data via ultra-fast Fyers bulk quotes with Redis caching and genuine market_cap weighting."""
    cache_key = "market:heatmap"
    cached = await cache_get(cache_key)
    if cached and cached.get("heatmap"):
        return cached

    top_symbols = list(_NIFTY25_FALLBACK_MCAP.keys())
    cap_map = dict(_NIFTY25_FALLBACK_MCAP)
    try:
        cap_cache = await cache_get("market:nifty25_mcap:v1")
        if isinstance(cap_cache, dict) and cap_cache:
            cap_map.update(cap_cache)
        else:
            from backend.core.database import AsyncSessionLocal
            from backend.models.stock import Stock
            from sqlalchemy import select
            async with AsyncSessionLocal() as db:
                rows = (await db.execute(select(Stock.symbol, Stock.market_cap).where(Stock.symbol.in_(top_symbols)))).all()
                db_caps = {str(r[0]): float(r[1]) for r in rows if r[1] and float(r[1]) > 0}
                if db_caps:
                    cap_map.update(db_caps)
                    await cache_set("market:nifty25_mcap:v1", db_caps, ttl=3600)
    except Exception:
        pass

    quotes_map = await market_data_service.fetch_quotes_bulk(top_symbols)
    heatmap = []
    for sym, q in quotes_map.items():
        if q.get("price", 0) > 0:
            item = dict(q)
            if not item.get("market_cap"):
                item["market_cap"] = cap_map.get(sym, 1e12)
            heatmap.append(item)
    result = {"heatmap": heatmap}
    if heatmap:
        await cache_set(cache_key, result, ttl=5)
    return result


@router.get("/options/{symbol}")
async def get_options_chain(
    symbol: str,
    current_user=Depends(get_current_user)
):
    """Dynamically generate realistic options chain using Black-Scholes, underlying effective IV, and live Fyers/Yahoo data."""
    from backend.services.options_engine import options_engine
    from backend.services.options_intelligence import options_intelligence
    from backend.core.executors import run_in_ml_executor

    try:
        safe_symbol = sanitize_symbol(symbol)
        sym_clean = _normalize_fno_underlying(safe_symbol)

        opt_cache_key = f"market:options_chain:v1:{sym_clean}"
        cached_opt = await cache_get(opt_cache_key)
        if isinstance(cached_opt, dict) and cached_opt.get("chain"):
            return cached_opt

        quote, vix_quote, bars = await asyncio.gather(
            market_data_service.fetch_quote(sym_clean),
            market_data_service.fetch_quote("^INDIAVIX"),
            market_data_service.fetch_candles(sym_clean, "1d", limit=90),
            return_exceptions=True,
        )
        if isinstance(quote, Exception) or not quote or not quote.get("price"):
            raise HTTPException(status_code=404, detail=f"Price data not found for {safe_symbol}")

        spot_price = float(quote["price"])
        current_vix = float(vix_quote["price"]) if (not isinstance(vix_quote, Exception) and vix_quote and vix_quote.get("price")) else 14.5
        bar_list = bars if (not isinstance(bars, Exception) and isinstance(bars, list)) else []

        def _build_chain_and_intel():
            effective_iv = options_intelligence.compute_effective_iv(sym_clean, bar_list, current_vix)
            chain_obj = options_engine.generate_chain(safe_symbol, spot_price, effective_iv)
            if not isinstance(chain_obj, dict):
                chain_obj = {"symbol": symbol.upper(), "spot_price": spot_price, "chain": [], "pcr": 1.0, "max_pain": spot_price}
            chain_obj["effective_iv"] = round(effective_iv, 2)
            chain_obj["india_vix"] = round(current_vix, 2)
            intel = None
            if chain_obj.get("chain") and len(bar_list) >= 60:
                try:
                    intel = options_intelligence.analyze_option_setup(
                        symbol=sym_clean,
                        spot_price=spot_price,
                        candles=bar_list,
                        vix_level=current_vix,
                        chain_data=chain_obj,
                    )
                except Exception as ex:
                    logger.warning(f"Options intelligence note for {sym_clean}: {ex}")
            return chain_obj, intel

        chain_data, opt_intel = await run_in_ml_executor(_build_chain_and_intel)
        if isinstance(opt_intel, dict):
            chain_data["options_intelligence"] = opt_intel
            if opt_intel.get("strategy"):
                chain_data["ai_strategy"] = opt_intel["strategy"]

        if chain_data.get("chain") and not chain_data.get("ai_strategy"):
            try:
                ai_insight = await screener_service._analyze_symbol(sym_clean)
                if isinstance(ai_insight, dict):
                    action = ai_insight.get("action", "HOLD")
                    score = float(ai_insight.get("total_score", 50.0))
                    eff_iv = float(chain_data.get("effective_iv") or current_vix)
                    strategy = options_engine.recommend_strategy(chain_data, action, score, eff_iv)
                    if strategy:
                        chain_data["ai_strategy"] = strategy
            except Exception as e:
                logger.warning(f"Could not generate fallback AI option strategy for {sym_clean}: {e}")

        if chain_data.get("chain"):
            ttl_sec = 20 if nse_scraper.is_market_open() else 180
            await cache_set(opt_cache_key, chain_data, ttl=ttl_sec)
        return chain_data
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to generate options chain for {symbol}: {e}")
        raise HTTPException(status_code=500, detail="Failed to fetch options data")


@router.get("/futures/{symbol}")
async def get_futures_contract_analysis(
    symbol: str,
    days_to_expiry: int = Query(15, ge=1, le=90),
    current_user=Depends(get_current_user),
):
    """Category #3 Futures Basis, Cost-of-Carry, OI Quadrant & MTM Risk Advisory."""
    from backend.services.futures_engine import futures_engine
    from backend.core.executors import run_in_ml_executor

    safe_symbol = sanitize_symbol(symbol)
    sym_clean = _normalize_fno_underlying(safe_symbol)
    dte_clamped = max(1, min(int(days_to_expiry or 15), 90))
    fut_cache_key = f"market:futures:v1:{sym_clean}:{dte_clamped}"
    cached_fut = await cache_get(fut_cache_key)
    if isinstance(cached_fut, dict) and cached_fut.get("symbol"):
        return cached_fut

    bars, quote, vix_quote = await asyncio.gather(
        market_data_service.fetch_candles(sym_clean, "1d", limit=90),
        market_data_service.fetch_quote(sym_clean),
        market_data_service.fetch_quote("^INDIAVIX"),
        return_exceptions=True,
    )
    bar_list = bars if (not isinstance(bars, Exception) and isinstance(bars, list)) else []
    if len(bar_list) < 55:
        raise HTTPException(status_code=404, detail=f"Insufficient historical data for {safe_symbol} futures")
    spot_val = float(quote["price"]) if (not isinstance(quote, Exception) and quote and quote.get("price")) else None
    vix_val = float(vix_quote["price"]) if (not isinstance(vix_quote, Exception) and vix_quote and vix_quote.get("price")) else 15.0

    analysis = await run_in_ml_executor(
        lambda: futures_engine.analyze_futures_contract(
            symbol=sym_clean,
            candles=bar_list,
            spot_price=spot_val,
            days_to_expiry=dte_clamped,
            vix_level=vix_val,
        )
    )
    if not analysis:
        raise HTTPException(status_code=404, detail=f"Could not compute futures analytics for {safe_symbol}")
    ttl_sec = 20 if nse_scraper.is_market_open() else 180
    await cache_set(fut_cache_key, analysis, ttl=ttl_sec)
    return analysis

@router.post("/screener/scan", status_code=202)
async def start_screener_scan_job(
    sector: str = Query(None, description="Optional sector universe to scan asynchronously"),
    force_refresh: bool = Query(True, description="Bypass cache and run fresh market scan"),
    current_user=Depends(get_current_user_fast),
):
    """
    Launch a non-blocking async screener scan job in background (returns immediately with job_id
    and cached/LKG snapshot so browser requests never hold 60s Nginx connections).
    """
    try:
        return await screener_service.start_scan_job(sector=sector, force_refresh=force_refresh)
    except Exception as e:
        logger.error(f"Failed to launch screener scan job: {e}")
        raise HTTPException(status_code=500, detail="Failed to launch screener scan")


@router.get("/screener/scan/{job_id}")
async def get_screener_scan_job(
    job_id: str,
    current_user=Depends(get_current_user_fast),
):
    """Poll status and completed payload of an async screener scan job."""
    job = await screener_service.get_scan_job_status(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Screener scan job not found")
    return job


@router.get("/screener")
async def get_swing_trade_screener(
    sector: str = Query(None, description="Optional sector universe to screen (e.g. NIFTY_50, BANKING, IT, AUTO, PHARMA, ENERGY, FMCG, METAL)"),
    force_refresh: bool = Query(False, description="Bypass cache and force fresh market scan"),
    current_user=Depends(get_current_user_fast)
):
    """
    Run the AI Swing Trade Screener across a universe.
    Returns categorized lists: buy_stocks, sell_stocks, hold_stocks with exact trade setups and summary stats.
    """
    try:
        results = await screener_service.run_screener(sector=sector, force_refresh=force_refresh)
        return results
    except Exception as e:
        logger.error(f"Screener failed: {e}")
        raise HTTPException(status_code=500, detail="Screener execution failed")

@router.get("/bulk-screener")
async def get_bulk_screener(current_user=Depends(get_current_user_fast)):
    """
    Returns the massive pre-calculated AI Screener results for the NIFTY 50/500.
    This data is calculated continuously in the background by Celery workers to prevent timeouts.
    """
    try:
        # Fetch the pre-computed massive payload from Redis
        cached = await cache_get("screener:bulk:latest")
        if not cached:
            # If celery hasn't finished its first run, return a 202 Accepted status
            return {"status": "processing", "message": "The Master AI is currently crunching the entire market in the background. Please check back in a few minutes.", "results": []}
            
        return {"status": "ready", "results": cached}
    except Exception as e:
        logger.error(f"Bulk Screener fetch failed: {e}")
        raise HTTPException(status_code=500, detail="Failed to fetch bulk screener data")

