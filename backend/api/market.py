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

            def _compute_regime_sync():
                ind = indicator_service.compute_all(candles)
                sigs = signal_engine.evaluate(ind, NIFTY_SYMBOL)
                from backend.services.regime_engine import classify_4state_macro_regime, analyze_multi_factor_vix
                last_c = float(candles[-1].get("close") or 0.0)
                e21 = float(ind.get("ema_21") or ind.get("ema_20") or 0.0)
                e50 = float(ind.get("ema_50") or 0.0)
                adx14 = float(ind.get("adx_14") or 22.0)
                q_c = classify_4state_macro_regime(
                    nifty_close=last_c,
                    nifty_ema20=e21,
                    nifty_ema50=e50,
                    nifty_adx=adx14,
                    vix_info=analyze_multi_factor_vix([], spot_vix=15.0),
                    benchmark_bars=candles,
                )
                return ind, sigs, q_c

            indicators, signals, q_cls = await asyncio.to_thread(_compute_regime_sync)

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
                "quant_regime": q_cls.get("quant_regime", "BULL_TREND"),
                "crash_lock_active": bool(q_cls.get("crash_lock_active", False)),
                "distribution_days_25d": int(q_cls.get("distribution_days_25d", 0)),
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

# Full 50-stock Nifty-50 Heatmap Registry (<= 50 exact Fyers single-call bulk cap, `U-191`)
_NIFTY50_HEATMAP_META = {
    **_NIFTY25_FALLBACK_MCAP,
    "ADANIENT.NS": 2_900_000_000_000, "ADANIPORTS.NS": 2_800_000_000_000, "APOLLOHOSP.NS": 1_000_000_000_000,
    "BAJAJ-AUTO.NS": 2_500_000_000_000, "BEL.NS": 2_200_000_000_000, "BPCL.NS": 1_350_000_000_000,
    "BRITANNIA.NS": 1_200_000_000_000, "CIPLA.NS": 1_250_000_000_000, "COALINDIA.NS": 2_600_000_000_000,
    "DRREDDY.NS": 1_100_000_000_000, "EICHERMOT.NS": 1_350_000_000_000, "GRASIM.NS": 1_750_000_000_000,
    "HDFCLIFE.NS": 1_400_000_000_000, "HEROMOTOCO.NS": 1_050_000_000_000, "HINDALCO.NS": 1_450_000_000_000,
    "INDUSINDBK.NS": 900_000_000_000, "JSWSTEEL.NS": 2_300_000_000_000, "NESTLEIND.NS": 2_200_000_000_000,
    "ONGC.NS": 3_200_000_000_000, "SBILIFE.NS": 1_650_000_000_000, "SHRIRAMFIN.NS": 1_150_000_000_000,
    "TATACONSUM.NS": 1_050_000_000_000, "TECHM.NS": 1_550_000_000_000, "TRENT.NS": 2_100_000_000_000,
    "WIPRO.NS": 2_900_000_000_000,
}

_HEATMAP_SECTORS = {
    "RELIANCE.NS": "Energy", "ONGC.NS": "Energy", "NTPC.NS": "Energy", "POWERGRID.NS": "Energy", "COALINDIA.NS": "Energy", "BPCL.NS": "Energy",
    "TCS.NS": "IT", "INFY.NS": "IT", "HCLTECH.NS": "IT", "WIPRO.NS": "IT", "TECHM.NS": "IT",
    "HDFCBANK.NS": "Banking", "ICICIBANK.NS": "Banking", "SBIN.NS": "Banking", "KOTAKBANK.NS": "Banking", "AXISBANK.NS": "Banking", "INDUSINDBK.NS": "Banking",
    "BAJFINANCE.NS": "Financials", "BAJAJFINSV.NS": "Financials", "HDFCLIFE.NS": "Financials", "SBILIFE.NS": "Financials", "SHRIRAMFIN.NS": "Financials",
    "MARUTI.NS": "Auto", "M&M.NS": "Auto", "TMPV.NS": "Auto", "BAJAJ-AUTO.NS": "Auto", "EICHERMOT.NS": "Auto", "HEROMOTOCO.NS": "Auto",
    "ITC.NS": "FMCG", "HINDUNILVR.NS": "FMCG", "NESTLEIND.NS": "FMCG", "BRITANNIA.NS": "FMCG", "TATACONSUM.NS": "FMCG",
    "SUNPHARMA.NS": "Pharma", "CIPLA.NS": "Pharma", "DRREDDY.NS": "Pharma", "APOLLOHOSP.NS": "Pharma",
    "TATASTEEL.NS": "Metals", "JSWSTEEL.NS": "Metals", "HINDALCO.NS": "Metals",
    "LT.NS": "Infra & CapGoods", "ULTRACEMCO.NS": "Materials", "GRASIM.NS": "Materials", "ADANIPORTS.NS": "Infra & CapGoods",
    "ADANIENT.NS": "Conglomerate", "BHARTIARTL.NS": "Telecom", "TITAN.NS": "Consumer", "TRENT.NS": "Consumer", "ASIANPAINT.NS": "Consumer", "BEL.NS": "Defence",
}


def _normalize_fno_underlying(symbol: str) -> str:
    safe_symbol = sanitize_symbol(symbol)
    idx_map = {
        "NIFTY": "^NSEI", "NIFTY50": "^NSEI", "NIFTY.NS": "^NSEI", "^NSEI": "^NSEI",
        "BANKNIFTY": "^NSEBANK", "NIFTYBANK": "^NSEBANK", "BANKNIFTY.NS": "^NSEBANK", "NSEBANK": "^NSEBANK", "^NSEBANK": "^NSEBANK",
        "FINNIFTY": "^CNXFIN", "FINNIFTY.NS": "^CNXFIN", "NIFTYFINSERVICE": "^CNXFIN", "^CNXFIN": "^CNXFIN",
        "MIDCPNIFTY": "^NSEMDCP50", "MIDCPNIFTY.NS": "^NSEMDCP50", "NIFTYMIDCAP": "^NSEMDCP50", "^NSEMDCP50": "^NSEMDCP50",
        "NIFTYIT": "^CNXIT", "NIFTYIT.NS": "^CNXIT", "CNXIT": "^CNXIT", "^CNXIT": "^CNXIT",
        "SENSEX": "^BSESN", "SENSEX.BO": "^BSESN", "BSESN": "^BSESN", "^BSESN": "^BSESN",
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

        # Enrich with full-universe internals (McClellan, 20/50/200 EMA ladder, 52W H/L, correlation, dist days)
        internals: dict = {}
        try:
            from backend.data.ingestion.bhavcopy_service import bhavcopy_service
            from backend.services.regime_engine import compute_full_universe_breadth
            bars_map = await asyncio.wait_for(
                bhavcopy_service.prefetch_local_daily_candles(nifty_sample + ["^NSEI", "^NSEMDCP50"], min_bars=60, max_stale_days=14),
                timeout=2.0,
            )
            if bars_map:
                bench_b = bars_map.pop("^NSEI", None)
                mid_b = bars_map.pop("^NSEMDCP50", None)
                internals = compute_full_universe_breadth(bars_map, benchmark_bars=bench_b, midcap_bars=mid_b)
        except Exception:
            internals = {}

        result = {
            "advancing": adv,
            "declining": dec,
            "unchanged": unch,
            "advance_decline_ratio": ratio,
            "pct_above_200ema": pct_200,
            "pct_above_200ema_estimated": real_200 is None,
            "breadth_signal": "bullish" if ratio > 1.2 else "bearish" if ratio < 0.8 else "neutral",
            "sample_size": len(quotes),
            "mcclellan_oscillator": internals.get("mcclellan_oscillator"),
            "pct_above_20ema": internals.get("pct_above_20ema"),
            "pct_above_50ema": internals.get("pct_above_50ema"),
            "new_52w_highs": internals.get("new_52w_highs"),
            "new_52w_lows": internals.get("new_52w_lows"),
            "distribution_days_25d": internals.get("distribution_days_25d"),
            "pairwise_corr_20d": internals.get("pairwise_corr_20d"),
            "mid_small_leadership_bullish": internals.get("mid_small_leadership_bullish"),
        }
        await cache_set(cache_key, result, ttl=60)
        return result
    except Exception as e:
        return {"advancing": 0, "declining": 0, "unchanged": 0, "advance_decline_ratio": 1.0, "pct_above_200ema": None, "breadth_signal": "neutral", "sample_size": 0}


@router.get("/sectors")
async def get_sector_performance(current_user=Depends(get_current_user)):
    """Get real-time 11-sector performance and RRG quadrant tags via Fyers/cache."""
    cache_key = "market:sectors:v4"
    cached = await cache_get(cache_key)
    if cached and cached.get("sectors"):
        return cached

    from backend.services.regime_engine import ALL_SECTOR_INDICES
    sector_indices = [{"name": s["name"], "symbol": s["symbol"]} for s in ALL_SECTOR_INDICES]

    symbols_list = [item["symbol"] for item in sector_indices]
    quotes_map, rrg_cached = await asyncio.gather(
        market_data_service.fetch_quotes_bulk(symbols_list),
        cache_get("market:sectors:rrg:v1"),
    )
    rrg_by_sym = {
        r["symbol"]: r for r in (rrg_cached.get("sectors") or []) if isinstance(r, dict) and r.get("symbol")
    } if isinstance(rrg_cached, dict) else {}

    sectors = []
    for item in sector_indices:
        name = item["name"]
        sym = item["symbol"]
        quote = quotes_map.get(sym)
        if not quote or quote.get("price", 0) <= 0:
            quote = await market_data_service.fetch_quote(sym)
        rrg_item = rrg_by_sym.get(sym) or {}
        if quote and quote.get("price", 0) > 0:
            sectors.append({
                "name": name,
                "symbol": sym,
                "price": quote.get("price", 0.0),
                "change": quote.get("change", 0.0),
                "change_pct": quote.get("change_pct", 0.0),
                "rrg_quadrant": rrg_item.get("quadrant"),
                "rs_ratio": rrg_item.get("rs_ratio"),
                "rs_momentum": rrg_item.get("rs_momentum"),
                "above_ema20": rrg_item.get("above_ema20"),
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
                    "rrg_quadrant": rrg_item.get("quadrant"),
                })

    result = {"sectors": sectors}
    if any(s.get("price", 0) > 0 for s in sectors):
        await cache_set(cache_key, result, ttl=60)
    return result


@router.get("/sectors/rrg")
async def get_sector_rrg(current_user=Depends(get_current_user)):
    """Compute 11-sector JdK Relative Rotation Graph (`RS_Ratio`, `RS_Momentum`, Quadrant) vs `^NSEI` (`U-034`)."""
    cache_key = "market:sectors:rrg:v1"
    cached = await cache_get(cache_key)
    if isinstance(cached, dict) and cached.get("sectors"):
        return cached

    async def _compute_rrg() -> dict:
        from backend.services.regime_engine import ALL_SECTOR_INDICES, compute_sector_rrg
        syms = [s["symbol"] for s in ALL_SECTOR_INDICES]
        sem = asyncio.Semaphore(4)

        async def _load_bar(sym: str):
            async with sem:
                try:
                    return await asyncio.wait_for(market_data_service.fetch_candles(sym, "1d", limit=130), timeout=4.5)
                except Exception:
                    return []

        results = await asyncio.gather(
            market_data_service.fetch_candles("^NSEI", "1d", limit=130),
            *[_load_bar(s) for s in syms],
            return_exceptions=True,
        )
        bench_bars = results[0] if isinstance(results[0], list) else []
        sec_bars_map = {
            s: res for s, res in zip(syms, results[1:]) if isinstance(res, list) and len(res) >= 25
        }
        rrg_map = compute_sector_rrg(sec_bars_map, bench_bars)
        ordered = [rrg_map[s["symbol"]] for s in ALL_SECTOR_INDICES if s["symbol"] in rrg_map]
        payload = {
            "benchmark": "^NSEI",
            "count": len(ordered),
            "sectors": ordered,
        }
        if ordered:
            await cache_set(cache_key, payload, ttl=180)
        return payload

    return await cache_manager.single_flight.execute(f"sf:{cache_key}", _compute_rrg)


@router.get("/fii-dii")
async def get_fii_dii(current_user=Depends(get_current_user)):
    """Get normalized FII/DII flow data with 3D/10D historical Z-scores & explicit fallback labeling (`U-036`)."""
    try:
        data = await nse_scraper.fetch_fii_dii_flows()
        if data:
            return {"fii_dii": data}
    except Exception:
        pass

    # Fallback: read latest persisted DB row cleanly before labeling unavailable
    try:
        from sqlalchemy import select
        from backend.core.database import AsyncSessionLocal
        from backend.models.market_foundations import FiiDiiDaily
        async with AsyncSessionLocal() as db:
            row = (
                await db.execute(select(FiiDiiDaily).order_by(FiiDiiDaily.trade_date.desc()).limit(1))
            ).scalars().first()
            if row:
                return {
                    "fii_dii": {
                        "trade_date": row.trade_date.isoformat(),
                        "fii_buy": float(row.fii_cash_buy or 0.0),
                        "fii_sell": float(row.fii_cash_sell or 0.0),
                        "fii_net": float(row.fii_cash_net or 0.0),
                        "dii_buy": float(row.dii_cash_buy or 0.0),
                        "dii_sell": float(row.dii_cash_sell or 0.0),
                        "dii_net": float(row.dii_cash_net or 0.0),
                        "fii_net_3d_z": float(row.fii_net_3d_z or 0.0),
                        "fii_net_10d_z": float(row.fii_net_10d_z or 0.0),
                        "is_fallback": True,
                        "source": "Last Cached DB Session",
                    }
                }
    except Exception:
        pass

    return {
        "fii_dii": {
            "trade_date": None,
            "fii_buy": 0.0,
            "fii_sell": 0.0,
            "fii_net": 0.0,
            "dii_buy": 0.0,
            "dii_sell": 0.0,
            "dii_net": 0.0,
            "fii_net_3d_z": 0.0,
            "fii_net_10d_z": 0.0,
            "is_fallback": True,
            "source": "Unavailable",
        }
    }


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
    """Get 50-stock Nifty-50 Heatmap with Market-Cap weighting, RS vs Nifty & F&O OI Delta (`U-191`)."""
    cache_key = "market:heatmap:v2"
    cached = await cache_get(cache_key)
    if cached and cached.get("heatmap"):
        return cached

    top_symbols = list(_NIFTY50_HEATMAP_META.keys())[:50]
    cap_map = dict(_NIFTY50_HEATMAP_META)
    fut_oi_map: dict[str, dict] = {}
    import os as _os
    if not _os.getenv("PYTEST_CURRENT_TEST"):
        try:
            cap_cache = await cache_get("market:nifty50_mcap:v1")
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
                        await cache_set("market:nifty50_mcap:v1", db_caps, ttl=3600)
            from backend.core.database import AsyncSessionLocal
            from backend.data.ingestion.bhavcopy_service import bhavcopy_service
            async with AsyncSessionLocal() as fdb:
                fut_oi_map = await asyncio.wait_for(bhavcopy_service.get_futures_db_context(fdb, top_symbols), timeout=1.5)
        except Exception:
            pass

    quotes_map, nsei_q = await asyncio.gather(
        market_data_service.fetch_quotes_bulk(top_symbols),
        market_data_service.fetch_quote("^NSEI"),
        return_exceptions=True,
    )
    if not isinstance(quotes_map, dict):
        quotes_map = {}
    nifty_chg = float(nsei_q.get("change_pct") or 0.0) if isinstance(nsei_q, dict) else 0.0

    heatmap = []
    sec_agg: dict[str, dict] = {}
    for sym, q in quotes_map.items():
        if q.get("price", 0) > 0:
            item = dict(q)
            mcap = float(item.get("market_cap") or cap_map.get(sym, 1e12))
            sec = _HEATMAP_SECTORS.get(sym, "Other")
            chg = float(item.get("change_pct") or 0.0)
            rs_nifty = round(chg - nifty_chg, 2)
            oi_ctx = fut_oi_map.get(sym) or {}
            item["market_cap"] = mcap
            item["sector"] = sec
            item["rs_vs_nifty_pct"] = rs_nifty
            item["oi_change_pct"] = float(oi_ctx.get("oi_change_pct") or 0.0)
            heatmap.append(item)
            sa = sec_agg.setdefault(sec, {"sector": sec, "total_mcap": 0.0, "weighted_chg": 0.0, "count": 0})
            sa["total_mcap"] += mcap
            sa["weighted_chg"] += chg * mcap
            sa["count"] += 1

    sector_summary = [
        {
            "sector": s["sector"],
            "count": s["count"],
            "avg_change_pct": round(s["weighted_chg"] / max(1.0, s["total_mcap"]), 2),
        }
        for s in sorted(sec_agg.values(), key=lambda x: x["total_mcap"], reverse=True)
    ]
    result = {"heatmap": heatmap, "sectors": sector_summary, "nifty_change_pct": round(nifty_chg, 2)}
    if heatmap:
        await cache_set(cache_key, result, ttl=5)
    return result


@router.get("/options/ban-list")
async def get_fno_ban_list(current_user=Depends(get_current_user)):
    """Return NSE F&O Security Ban (>=95% MWPL) & near-ban (>=80% MWPL) monitor (`U-156`)."""
    from backend.data.ingestion.nse_scraper import nse_scraper
    return await nse_scraper.fetch_fno_ban_and_mwpl()


@router.post("/options/payoff")
async def compute_custom_options_payoff(
    payload: dict,
    current_user=Depends(get_current_user),
):
    """Multi-leg PnL(Spot, Time, IV Crush) strategy payoff simulator, portfolio Greeks & margin (`U-153`, `U-164`)."""
    from backend.services.options_engine import OptionsChainGenerator

    legs = payload.get("legs") or []
    spot_price = float(payload.get("spot_price") or 0.0)
    if spot_price <= 0 or not legs or len(legs) > 8:
        raise HTTPException(status_code=400, detail="Provide positive spot_price and 1..8 option legs.")
    symbol = sanitize_symbol(str(payload.get("symbol") or "NIFTY"))
    lot_size = int(payload.get("lot_size") or OptionsChainGenerator.get_lot_size(_normalize_fno_underlying(symbol), spot_price=spot_price))
    lots = max(1, min(int(payload.get("lots") or 1), 100))
    dte = max(0, min(int(payload.get("days_to_expiry") or 5), 180))
    iv_pct = max(5.0, min(float(payload.get("iv_pct") or 15.0), 150.0))
    q_div = max(0.0, min(float(payload.get("dividend_yield") or 0.0), 0.15))

    return OptionsChainGenerator.compute_multi_leg_payoff(
        spot_price=spot_price,
        legs=legs,
        days_to_expiry=dte,
        iv_pct=iv_pct,
        lot_size=lot_size,
        lots=lots,
        q=q_div,
    )


@router.get("/options/{symbol}/gex")
async def get_options_gex_surface(
    symbol: str,
    expiry: Optional[str] = Query(None),
    current_user=Depends(get_current_user),
):
    """Return Net Dealer Gamma Exposure (`GEX`), Gamma Flip price, Volatility Smile & Unusual OI flow (`U-146`, `U-147`, `U-159`)."""
    chain_obj = await get_options_chain(symbol=symbol, expiry=expiry, current_user=current_user)
    return {
        "symbol": chain_obj.get("symbol"),
        "spot_price": chain_obj.get("spot_price"),
        "expiry_date": chain_obj.get("expiry_date"),
        "gex": chain_obj.get("gex") or {},
        "volatility_surface": chain_obj.get("volatility_surface") or {},
        "oi_flow_summary": chain_obj.get("oi_flow_summary") or {},
        "max_pain_pin_band": chain_obj.get("max_pain_pin_band") or {},
        "put_call_parity": chain_obj.get("put_call_parity") or {},
        "unusual_activity": chain_obj.get("unusual_activity") or [],
    }


@router.get("/options/{symbol}")
async def get_options_chain(
    symbol: str,
    expiry: Optional[str] = Query(None),
    current_user=Depends(get_current_user)
):
    """Dynamically generate institutional options chain with real IV solver, 2nd-order Greeks, GEX, Vol-Edge & Ban Check (`U-144`..`U-168`)."""
    from backend.services.options_engine import options_engine
    from backend.services.options_intelligence import load_iv_pcr_history_context, options_intelligence
    from backend.core.executors import run_in_ml_executor

    try:
        safe_symbol = sanitize_symbol(symbol)
        sym_clean = _normalize_fno_underlying(safe_symbol)
        exp_tag = (expiry or "near").strip()[:10]

        opt_cache_key = f"market:options_chain:v2:{sym_clean}:{exp_tag}"
        cached_opt = await cache_get(opt_cache_key)
        if isinstance(cached_opt, dict) and cached_opt.get("chain"):
            return cached_opt

        quote, vix_quote, bars, ban_data = await asyncio.gather(
            market_data_service.fetch_quote(sym_clean),
            market_data_service.fetch_quote("^INDIAVIX"),
            market_data_service.fetch_candles(sym_clean, "1d", limit=90),
            nse_scraper.fetch_fno_ban_and_mwpl(),
            return_exceptions=True,
        )
        if isinstance(quote, Exception) or not quote or not quote.get("price"):
            raise HTTPException(status_code=404, detail=f"Price data not found for {safe_symbol}")

        spot_price = float(quote["price"])
        current_vix = float(vix_quote["price"]) if (not isinstance(vix_quote, Exception) and vix_quote and vix_quote.get("price")) else 14.5
        bar_list = bars if (not isinstance(bars, Exception) and isinstance(bars, list)) else []
        effective_iv = options_intelligence.compute_effective_iv(sym_clean, bar_list, current_vix)

        ban_dict = ban_data if isinstance(ban_data, dict) else {}
        mwpl_map = ban_dict.get("mwpl_map") or {}
        from backend.services.expiry_calendar import normalize_fno_key
        fn_key = normalize_fno_key(sym_clean)
        ban_entry = mwpl_map.get(sym_clean) or mwpl_map.get(fn_key) or {}
        fno_ban_active = bool(ban_entry.get("in_ban")) or (fn_key in set(ban_dict.get("ban_symbols") or [])) or (sym_clean in set(ban_dict.get("ban_symbols") or []))

        iv_hist_ctx: dict = {}
        days_to_earnings: Optional[int] = None
        import os as _os
        if not _os.getenv("PYTEST_CURRENT_TEST"):
            try:
                from backend.core.database import AsyncSessionLocal
                async with AsyncSessionLocal() as _odb:
                    iv_hist_ctx = await asyncio.wait_for(load_iv_pcr_history_context(_odb, sym_clean), timeout=1.2)
            except Exception:
                iv_hist_ctx = {}

        from backend.services.options_chain_feeder import fetch_option_chain
        chain_data = await fetch_option_chain(sym_clean, spot_price, effective_iv, expiry_date=expiry)

        def _build_intel_only():
            if not isinstance(chain_data, dict):
                return {"symbol": symbol.upper(), "spot_price": spot_price, "chain": [], "pcr": 1.0, "max_pain": spot_price}, None
            chain_obj = dict(chain_data)
            chain_obj["effective_iv"] = round(effective_iv, 2)
            chain_obj["india_vix"] = round(current_vix, 2)
            chain_obj["fno_ban_active"] = fno_ban_active
            chain_obj["mwpl_used_pct"] = float(ban_entry.get("mwpl_used_pct") or 0.0)
            intel = None
            if chain_obj.get("chain") and len(bar_list) >= 60:
                try:
                    intel = options_intelligence.analyze_option_setup(
                        symbol=sym_clean,
                        spot_price=spot_price,
                        candles=bar_list,
                        vix_level=current_vix,
                        chain_data=chain_obj,
                        fno_ban_active=fno_ban_active,
                        iv_history=iv_hist_ctx,
                        days_to_earnings=days_to_earnings,
                    )
                except Exception as ex:
                    logger.warning(f"Options intelligence note for {sym_clean}: {ex}")
            return chain_obj, intel

        chain_data, opt_intel = await run_in_ml_executor(_build_intel_only)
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

    fctx: dict = {}
    expected_div_rs = 0.0
    import os as _os
    if not _os.getenv("PYTEST_CURRENT_TEST"):
        try:
            from backend.data.ingestion.bhavcopy_service import bhavcopy_service
            from backend.core.database import AsyncSessionLocal
            async with AsyncSessionLocal() as _fdb:
                ctx_map = await asyncio.wait_for(bhavcopy_service.get_futures_db_context(_fdb, [sym_clean]), timeout=1.5)
                fctx = ctx_map.get(sym_clean) or {}
            # Dividend-adjusted fair basis (`U-180`): check 24h cached corporate actions
            if not sym_clean.startswith("^"):
                ca = await asyncio.wait_for(nse_scraper.fetch_corporate_actions(sym_clean), timeout=1.5)
                divs = (ca or {}).get("dividends") or []
                if divs and spot_val:
                    latest_d = divs[0]
                    # Apply annual dividend expectation approximation if recent recurring payer
                    expected_div_rs = round(float(latest_d.get("amount") or 0.0) * (dte_clamped / 365.0), 2)
        except Exception:
            fctx = {}

    analysis = await run_in_ml_executor(
        lambda: futures_engine.analyze_futures_contract(
            symbol=sym_clean,
            candles=bar_list,
            spot_price=spot_val,
            futures_price=fctx.get("futures_price"),
            days_to_expiry=dte_clamped,
            near_oi=fctx.get("near_oi"),
            next_oi=fctx.get("next_oi"),
            oi_change_pct=float(fctx.get("oi_change_pct") or 0.0),
            oi_3d_pct=fctx.get("oi_3d_pct"),
            oi_5d_pct=fctx.get("oi_5d_pct"),
            oi_intensity_ratio=fctx.get("oi_intensity_ratio"),
            rollover_spread=fctx.get("rollover_spread"),
            mwpl_used_pct=float(fctx.get("mwpl_used_pct") or 0.0),
            vix_level=vix_val,
            expected_dividends_rs=expected_div_rs,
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

