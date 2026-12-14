"""Stocks API router."""

import asyncio
import copy
import math
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from backend.core.logging_config import get_logger
from backend.core.database import get_db
from backend.core.auth import get_current_user
from backend.core.cache import cache_get, cache_set
from backend.core.cache_manager import cache_manager
from backend.core.executors import run_in_ml_executor
from backend.core.param_validator import sanitize_symbol, validate_timeframe
from backend.data.ingestion.nse_scraper import nse_scraper
from backend.services.market_data import market_data_service
from backend.services.indicators import indicator_service
from backend.services.signals import signal_engine
from backend.services.ai_engine import ai_engine_service
from backend.services.risk_analysis import analyse_risk

logger = get_logger(__name__)

router = APIRouter()

# In-flight tracker for background fundamental info lookups to prevent duplicate concurrent tasks
_inflight_info_lookups: set[str] = set()


def _attach_anchored_vwap(series_candles: list[dict], anchor_date: str) -> None:
    """Attach anchored VWAP values onto candle dicts in place with timezone-safe index lookup."""
    from backend.services.indicators import calculate_anchored_vwap, candles_to_df
    import pandas as pd

    df = candles_to_df(series_candles)
    avwap_series = calculate_anchored_vwap(df, anchor_date)
    index_tz = getattr(avwap_series.index, "tz", None)
    for c in series_candles:
        ts = pd.to_datetime(c.get("timestamp"), errors="coerce")
        if pd.notna(ts):
            if index_tz is not None:
                ts = ts.tz_localize(index_tz) if getattr(ts, "tzinfo", None) is None else ts.tz_convert(index_tz)
            elif getattr(ts, "tzinfo", None) is not None:
                ts = ts.tz_localize(None)
        if ts in avwap_series.index and not pd.isna(avwap_series[ts]):
            c["anchored_vwap"] = round(float(avwap_series[ts]), 4)
        else:
            c["anchored_vwap"] = None


def _compute_insight_pipeline_sync(
    candles: list[dict],
    quote_symbol: str,
    safe_tf: str,
    anchor_date: str | None,
) -> tuple[dict, list[dict], list[dict], list[dict], object, dict]:
    """
    Execute all CPU-bound indicator, pattern, signal, AI ensemble, and risk calculations
    together inside the segregated ML executor so the FastAPI event loop stays non-blocking.
    """
    try:
        indicators = indicator_service.compute_all(candles) if len(candles) >= 30 else {}
    except Exception:
        indicators = {}

    try:
        series_candles = indicator_service.compute_for_candles_series(candles)
    except Exception:
        series_candles = candles

    if anchor_date and len(series_candles) > 0:
        try:
            _attach_anchored_vwap(series_candles, anchor_date)
        except Exception:
            pass

    patterns = []
    if len(series_candles) >= 10:
        from backend.services.indicators import candles_to_df, detect_candlestick_patterns
        try:
            patterns = [
                {"timestamp": timestamp.isoformat(), "pattern": pattern}
                for timestamp, pattern in detect_candlestick_patterns(candles_to_df(series_candles)).dropna().items()
            ]
        except Exception:
            patterns = []

    signals = []
    if indicators:
        try:
            signals = signal_engine.evaluate(indicators, quote_symbol, safe_tf)
        except Exception:
            signals = []

    ai_score = None
    if indicators:
        try:
            ai_score = ai_engine_service.score(indicators, quote_symbol, candles=candles)
        except Exception:
            ai_score = None

    try:
        risk = analyse_risk(series_candles)
    except Exception as e:
        risk = {"level": "UNKNOWN", "reason": str(e)}

    chartist = {}
    try:
        from backend.services.chartist_engine import compute_chartist_analysis
        chartist = compute_chartist_analysis(series_candles, indicators=indicators)
    except Exception:
        chartist = {"available": False}

    return indicators, series_candles, patterns, signals, ai_score, risk, chartist


def _overlay_live_quote_on_insight(
    cached_payload: dict,
    live_quote: dict | None,
    safe_symbol: str,
) -> dict:
    """Clone a cached /insight payload and overlay a fresh live quote tip cleanly."""
    payload = copy.deepcopy(cached_payload)
    if not live_quote or not isinstance(live_quote, dict):
        return payload

    try:
        live_price = float(live_quote.get("price") or 0.0)
    except (TypeError, ValueError):
        live_price = 0.0
    if not math.isfinite(live_price) or live_price <= 0:
        return payload

    quote = dict(payload.get("quote") or {})
    for key in (
        "price",
        "change",
        "change_percent",
        "change_pct",
        "volume",
        "high",
        "low",
        "open",
        "prev_close",
        "timestamp",
        "source",
        "exchange",
    ):
        if live_quote.get(key) is not None:
            quote[key] = live_quote[key]

    hi = float(quote.get("52w_high") or 0.0)
    lo = float(quote.get("52w_low") or 0.0)
    if hi > 0:
        quote["52w_high"] = round(max(hi, live_price), 2)
    if lo > 0:
        quote["52w_low"] = round(min(lo, live_price), 2)

    quote["symbol"] = str(quote.get("symbol") or safe_symbol)
    quote["timestamp"] = str(quote.get("timestamp") or datetime.now(timezone.utc).isoformat())
    payload["quote"] = quote
    payload["as_of"] = quote["timestamp"]
    if isinstance(payload.get("candles"), list) and payload["candles"]:
        payload["candles"] = market_data_service.synchronize_candle_tip(payload["candles"], quote)
    st = payload.get("swing_trade")
    if isinstance(st, dict) and isinstance(st.get("trade_plan"), dict):
        tp = dict(st["trade_plan"])
        tp["current_price"] = round(live_price, 2)
        tp["cmp"] = round(live_price, 2)
        t_px = float(tp.get("target_price") or 0.0)
        s_px = float(tp.get("stop_loss") or 0.0)
        if t_px > 0 and live_price > 0:
            tp["cmp_gain_pct"] = round(abs(t_px - live_price) / live_price * 100.0, 2)
        if s_px > 0 and live_price > 0:
            tp["cmp_risk_pct"] = round(abs(live_price - s_px) / live_price * 100.0, 2)
        st = dict(st)
        st["trade_plan"] = tp
        payload["swing_trade"] = st
    return payload


@router.get("/{symbol}/insight")
async def get_stock_insight(
    symbol: str,
    timeframe: str = Query("1d"),
    anchor_date: str | None = Query(None, description="ISO date to anchor VWAP calculation"),
    force_refresh: bool = Query(False, description="Bypass cached insight payload"),
    current_user=Depends(get_current_user),
):
    """One live, UI-ready view of price action, risk, technicals and recent news."""
    from backend.data.ingestion.news_scraper import fetch_stock_news
    from backend.services.screener import screener_service

    safe_symbol = sanitize_symbol(symbol)
    safe_tf = validate_timeframe(timeframe)
    insight_cache_key = f"stock:insight:v2:{safe_symbol}:{safe_tf}:{anchor_date or 'none'}"

    try:
        if not force_refresh:
            cached_insight = await cache_manager.get(insight_cache_key)
            if isinstance(cached_insight, dict) and cached_insight.get("candles"):
                try:
                    live_quote = await market_data_service.fetch_quote(safe_symbol)
                except Exception:
                    live_quote = None
                return _overlay_live_quote_on_insight(cached_insight, live_quote, safe_symbol)

        async def _compute_full_insight() -> dict:
            if not force_refresh:
                rechecked = await cache_manager.get(insight_cache_key)
                if isinstance(rechecked, dict) and rechecked.get("candles"):
                    return rechecked

            # Fetch optimal 500 candles (~2 years of daily data), quote, news & events first so swing analysis
            # uses the exact same live CMP & daily candle history rendered on ChartPage.
            fetch_limit = 500

            results = await asyncio.gather(
                market_data_service.fetch_quote(safe_symbol),
                market_data_service.fetch_candles(safe_symbol, safe_tf, limit=fetch_limit),
                fetch_stock_news(safe_symbol),
                market_data_service.fetch_corporate_events(safe_symbol),
                return_exceptions=True,
            )
            quote = results[0] if not isinstance(results[0], Exception) else None
            candles = results[1] if (not isinstance(results[1], Exception) and isinstance(results[1], list)) else []
            news = results[2] if (not isinstance(results[2], Exception) and isinstance(results[2], list)) else []
            events = results[3] if (not isinstance(results[3], Exception) and isinstance(results[3], dict)) else {}

            if not quote or not isinstance(quote, dict):
                if candles and len(candles) > 0:
                    last_c = candles[-1]
                    quote = {
                        "symbol": safe_symbol,
                        "name": safe_symbol,
                        "price": float(last_c.get("close", 0.0)),
                        "change": 0.0,
                        "change_percent": 0.0,
                        "timestamp": str(last_c.get("timestamp") or datetime.now(timezone.utc).isoformat()),
                    }
                else:
                    raise HTTPException(status_code=404, detail=f"No quote data found for {safe_symbol}")

            # Synchronize candle tip with live quote to ensure latest bar and indicators reflect CMP
            candles = market_data_service.synchronize_candle_tip(candles, quote)

            try:
                swing_res = await screener_service._analyze_symbol(
                    safe_symbol,
                    force_refresh=bool(force_refresh),
                    prefetched_quote=quote if isinstance(quote, dict) else None,
                    prefetched_candles=candles[-250:] if (safe_tf == "1d" and len(candles) >= 30) else None,
                )
                swing_trade = swing_res if isinstance(swing_res, dict) else {}
            except Exception:
                swing_trade = {}

            price = float(quote.get("price", 0.0))

            # Compute dynamic 52W High & Low from historical candles or preserved metadata
            existing_52w_high = float(quote.get("52w_high") or 0.0)
            existing_52w_low = float(quote.get("52w_low") or 0.0)

            if candles and len(candles) >= 20 and price > 0:
                year_candles = candles[-252:]
                highs = []
                lows = []
                for c in year_candles:
                    try:
                        h = float(c.get("high", price))
                        l = float(c.get("low", price))
                        if math.isfinite(h) and h > 0:
                            highs.append(h)
                        if math.isfinite(l) and l > 0:
                            lows.append(l)
                    except (ValueError, TypeError):
                        continue
                calc_high = max(highs) if highs else price
                calc_low = min(lows) if lows else price
                quote["52w_high"] = round(max(calc_high, existing_52w_high) if existing_52w_high > 0 else calc_high, 2)
                quote["52w_low"] = round(min(calc_low, existing_52w_low) if existing_52w_low > 0 else calc_low, 2)
            elif existing_52w_high > 0 and existing_52w_low > 0:
                quote["52w_high"] = round(existing_52w_high, 2)
                quote["52w_low"] = round(existing_52w_low, 2)
            else:
                try:
                    info = await market_data_service.get_stock_info(safe_symbol)
                    if info:
                        h = float(info.get("fiftyTwoWeekHigh") or info.get("52w_high") or 0.0)
                        l = float(info.get("fiftyTwoWeekLow") or info.get("52w_low") or 0.0)
                        if h > 0:
                            existing_52w_high = h
                        if l > 0:
                            existing_52w_low = l
                except Exception:
                    pass
                quote["52w_high"] = round(existing_52w_high if existing_52w_high > 0 else price, 2)
                quote["52w_low"] = round(existing_52w_low if existing_52w_low > 0 else price, 2)

            # Populate Market Cap from swing_trade or stock info
            if swing_trade and swing_trade.get("market_cap"):
                quote["market_cap"] = swing_trade["market_cap"]
            elif not quote.get("market_cap"):
                try:
                    info = await market_data_service.get_stock_info(safe_symbol)
                    if info and info.get("market_cap"):
                        quote["market_cap"] = info["market_cap"]
                except Exception:
                    pass

            quote_symbol = str(quote.get("symbol") or safe_symbol)
            quote_timestamp = str(quote.get("timestamp") or datetime.now(timezone.utc).isoformat())
            quote["symbol"] = quote_symbol
            quote["timestamp"] = quote_timestamp

            indicators, series_candles, patterns, signals, ai_score, risk, chartist = await run_in_ml_executor(
                _compute_insight_pipeline_sync,
                candles,
                quote_symbol,
                safe_tf,
                anchor_date,
            )
            if isinstance(chartist, dict) and isinstance(events, dict):
                chartist["events"] = events

            payload = {
                "symbol": quote_symbol,
                "timeframe": safe_tf,
                "as_of": quote_timestamp,
                "quote": quote,
                "swing_trade": swing_trade if isinstance(swing_trade, dict) else {},
                "candles": series_candles if isinstance(series_candles, list) else [],
                "risk": risk,
                "indicators": indicators if isinstance(indicators, dict) else {},
                "signals": signals if isinstance(signals, list) else [],
                "ai_score": ai_score,
                "patterns": patterns if isinstance(patterns, list) else [],
                "events": events if isinstance(events, dict) else {},
                "chartist": chartist if isinstance(chartist, dict) else {},
                "news": news if isinstance(news, list) else [],
                "data_note": "Prices are provider-delayed when the exchange or upstream source does not supply a live tick.",
            }

            if payload["candles"] and price > 0:
                insight_ttl = 20 if nse_scraper.is_market_open() else 300
                await cache_manager.set(insight_cache_key, copy.deepcopy(payload), ttl=insight_ttl)

            return payload

        if force_refresh:
            return await _compute_full_insight()
        return await cache_manager.single_flight.execute(insight_cache_key, _compute_full_insight)

    except HTTPException:
        raise
    except Exception as exc:
        logger.error(f"Unhandled error in get_stock_insight for {symbol}: {exc}", exc_info=True)
        # Construct ultra-safe fallback payload so the ChartPage UI never crashes with 500
        fallback_quote = {
            "symbol": safe_symbol,
            "name": safe_symbol,
            "price": 0.0,
            "change": 0.0,
            "change_percent": 0.0,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        return {
            "symbol": safe_symbol,
            "timeframe": safe_tf,
            "as_of": fallback_quote["timestamp"],
            "quote": fallback_quote,
            "swing_trade": {},
            "candles": [],
            "risk": {"level": "LOW", "score": 30, "reason": "Insufficient data for detailed risk assessment"},
            "indicators": {},
            "signals": [],
            "ai_score": None,
            "patterns": [],
            "events": {},
            "news": [],
            "data_note": "Insight calculations temporarily operating in safe fallback mode.",
        }


@router.get("/search")
async def search_stocks(
    q: str = Query(..., min_length=1, max_length=100, description="Stock name or symbol"),
    current_user=Depends(get_current_user),
):
    """Search stocks by name or symbol."""
    safe_q = q.strip()[:100]
    results = await market_data_service.search_stocks(safe_q)
    return {"results": results}


@router.get("/{symbol}/quote")
async def get_quote(symbol: str, current_user=Depends(get_current_user)):
    """Get live quote for a stock."""
    safe_symbol = sanitize_symbol(symbol)
    quote = await market_data_service.fetch_quote(safe_symbol)
    if not quote:
        raise HTTPException(status_code=404, detail=f"No quote data found for {safe_symbol}")
    if not quote.get("market_cap") or quote.get("market_cap") == 0:
        clean_sym = safe_symbol.replace("NSE:", "").replace("BSE:", "").replace("-EQ", "").replace("-INDEX", "").replace(".BO", "").replace(".NS", "").replace("^", "").strip().upper()
        is_index = safe_symbol.startswith("^") or safe_symbol.endswith("-INDEX") or clean_sym in ("NIFTY50", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "INDIAVIX")
        try:
            cached_info = await cache_get(f"info:{clean_sym}")
            if cached_info and cached_info.get("market_cap"):
                quote["market_cap"] = cached_info["market_cap"]
            elif not is_index and clean_sym not in _inflight_info_lookups:
                _inflight_info_lookups.add(clean_sym)
                async def _bg_fetch_info():
                    try:
                        await market_data_service.get_stock_info(safe_symbol)
                    except Exception:
                        pass
                    finally:
                        _inflight_info_lookups.discard(clean_sym)
                asyncio.create_task(_bg_fetch_info())
        except Exception:
            pass
    return quote


@router.get("/{symbol}/candles")
async def get_candles(
    symbol: str,
    timeframe: str = Query("1d", description="Timeframe: 1m, 5m, 15m, 30m, 1h, 1d, 1w"),
    limit: int = Query(750, ge=1, le=2000),
    start_date: str | None = Query(None),
    end_date: str | None = Query(None),
    anchor_date: str | None = Query(None, description="ISO date to anchor VWAP calculation"),
    current_user=Depends(get_current_user),
):
    """Get OHLCV candlestick data with indicator series. Guarantees minimum 2-year 1D data."""
    safe_symbol = sanitize_symbol(symbol)
    safe_tf = validate_timeframe(timeframe)
    # Promote standard 1Y requests (250/300) cleanly to 500 bars (~2Y within 2 chunks) without expanding short windows
    effective_limit = 500 if (safe_tf in ("1d", "1w", "1mo") and limit in (250, 300)) else limit

    cache_key = f"candles_series:{safe_symbol}:{safe_tf}:{effective_limit}"
    use_cache = not anchor_date and not start_date and not end_date
    if use_cache:
        cached = await cache_get(cache_key)
        if cached:
            return JSONResponse(content=cached)

        async def _load_and_cache_candles():
            inner_cached = await cache_get(cache_key)
            if inner_cached:
                return inner_cached
            candles = await market_data_service.fetch_candles(safe_symbol, safe_tf, effective_limit, start_date, end_date)
            series_candles = await run_in_ml_executor(indicator_service.compute_for_candles_series, candles)
            payload = {"symbol": safe_symbol, "timeframe": safe_tf, "candles": series_candles}
            await cache_set(cache_key, payload, ttl=15)
            return payload

        payload = await cache_manager.single_flight.execute(f"sf:{cache_key}", _load_and_cache_candles)
        return JSONResponse(content=payload)

    candles = await market_data_service.fetch_candles(safe_symbol, safe_tf, effective_limit, start_date, end_date)
    series_candles = await run_in_ml_executor(indicator_service.compute_for_candles_series, candles)

    if anchor_date and len(series_candles) > 0:
        _attach_anchored_vwap(series_candles, anchor_date)

    return JSONResponse(content={"symbol": safe_symbol, "timeframe": safe_tf, "candles": series_candles})


@router.get("/{symbol}/indicators")
async def get_indicators(
    symbol: str,
    timeframe: str = Query("1d"),
    current_user=Depends(get_current_user),
):
    """Get computed technical indicators."""
    safe_symbol = sanitize_symbol(symbol)
    safe_tf = validate_timeframe(timeframe)
    candles = await market_data_service.fetch_candles(safe_symbol, safe_tf, limit=250)
    if len(candles) < 30:
        raise HTTPException(status_code=422, detail="Insufficient data to compute indicators")
    indicators = await asyncio.to_thread(indicator_service.compute_all, candles)
    return {"symbol": safe_symbol, "timeframe": safe_tf, "indicators": indicators}


@router.get("/{symbol}/signals")
async def get_signals(
    symbol: str,
    timeframe: str = Query("1d"),
    current_user=Depends(get_current_user),
):
    """Get rule-based trading signals with explanations."""
    safe_symbol = sanitize_symbol(symbol)
    safe_tf = validate_timeframe(timeframe)
    candles = await market_data_service.fetch_candles(safe_symbol, safe_tf, limit=250)
    if len(candles) < 30:
        raise HTTPException(status_code=422, detail="Insufficient data to compute signals")
    indicators = await asyncio.to_thread(indicator_service.compute_all, candles)
    signals = await asyncio.to_thread(signal_engine.evaluate, indicators, safe_symbol, safe_tf)
    return {"symbol": safe_symbol, "timeframe": safe_tf, "signals": signals}


@router.get("/{symbol}/ai-score")
async def get_ai_score(
    symbol: str,
    timeframe: str = Query("1d"),
    mode: str = Query("SWING", description="Trading mode: SWING, INTRADAY, FNO"),
    segment: str = Query("AUTO", description="Segment: AUTO, LARGE_CAP, MID_CAP, SMALL_CAP, FAST_GROWTH"),
    current_user=Depends(get_current_user),
):
    """Get specialized AI buy/hold/sell score with SHAP-style explanation, horizon & segment routing."""
    safe_symbol = sanitize_symbol(symbol)
    safe_tf = validate_timeframe(timeframe)
    quote_task = market_data_service.fetch_quote(safe_symbol)
    candles_task = market_data_service.fetch_candles(safe_symbol, safe_tf, limit=250)
    info_task = market_data_service.get_stock_info(safe_symbol)
    quote, candles, info = await asyncio.gather(quote_task, candles_task, info_task, return_exceptions=True)
    if isinstance(candles, Exception) or len(candles) < 30:
        raise HTTPException(status_code=422, detail="Insufficient data to compute AI score")
    if not isinstance(quote, Exception) and quote:
        candles = market_data_service.synchronize_candle_tip(candles, quote)
    fundamentals = info if not isinstance(info, Exception) else {}

    def _run_ai_score():
        indicators = indicator_service.compute_all(candles)
        return ai_engine_service.score(
            indicators, safe_symbol, candles=candles, trading_mode=mode, segment=segment, fundamentals=fundamentals
        )

    return await run_in_ml_executor(_run_ai_score)


@router.get("/{symbol}/info")
async def get_stock_info(symbol: str, current_user=Depends(get_current_user)):
    """Get company fundamentals and metadata."""
    safe_symbol = sanitize_symbol(symbol)
    info = await market_data_service.get_stock_info(safe_symbol)
    if not info:
        raise HTTPException(status_code=404, detail=f"No info found for {safe_symbol}")
    return info


@router.get("/{symbol}/patterns")
async def get_patterns(
    symbol: str,
    timeframe: str = Query("1d"),
    limit: int = Query(250),
    current_user=Depends(get_current_user)
):
    """Get detected candlestick patterns for a symbol."""
    from backend.services.indicators import detect_candlestick_patterns, candles_to_df
    import pandas as pd
    
    safe_symbol = sanitize_symbol(symbol)
    safe_tf = validate_timeframe(timeframe)
    candles = await market_data_service.fetch_candles(safe_symbol, safe_tf, limit=limit)
    if len(candles) < 10:
        return {"symbol": safe_symbol, "patterns": []}

    def _compute_pats():
        df = candles_to_df(candles)
        patterns_series = detect_candlestick_patterns(df)
        out = []
        for ts, pattern in patterns_series.dropna().items():
            out.append({"timestamp": ts.isoformat(), "pattern": pattern})
        return out

    result = await run_in_ml_executor(_compute_pats)
    return {"symbol": safe_symbol, "timeframe": safe_tf, "patterns": result}


@router.get("/{symbol}/volume-profile")
async def get_volume_profile(
    symbol: str,
    timeframe: str = Query("1d"),
    limit: int = Query(250, ge=20, le=1000),
    num_bins: int = Query(50, ge=10, le=200),
    current_user=Depends(get_current_user),
):
    """Compute volume profile (POC, VAH, VAL) for a symbol cleanly off the asyncio loop with Redis cache."""
    from backend.services.volume_profile import calculate_volume_profile
    from backend.services.indicators import candles_to_df

    safe_symbol = sanitize_symbol(symbol)
    safe_tf = validate_timeframe(timeframe)
    vp_key = f"stocks:vp:v1:{safe_symbol}:{safe_tf}:{limit}:{num_bins}"
    cached = await cache_get(vp_key)
    if isinstance(cached, dict) and cached.get("symbol"):
        return cached

    candles = await market_data_service.fetch_candles(safe_symbol, safe_tf, limit=limit)
    if len(candles) < 10:
        raise HTTPException(status_code=422, detail="Insufficient data for volume profile")

    profile = await run_in_ml_executor(
        lambda: calculate_volume_profile(candles_to_df(candles), num_bins=num_bins)
    )
    payload = {"symbol": safe_symbol, "timeframe": safe_tf, **profile}
    await cache_set(vp_key, payload, ttl=60)
    return payload


@router.get("/{symbol}/depth")
async def get_stock_market_depth(
    symbol: str,
    simulate: bool = Query(False, description="If True, return static simulated depth even when market is closed"),
    current_user=Depends(get_current_user),
):
    """
    Get 5-level market depth (Level 2 order book) for a symbol with zero Fyers rate limit exhaustion.
    Returns bids, asks, total buy/sell quantities, spread, circuit limits, and order book imbalance.
    """
    from backend.services.market_depth_service import market_depth_service

    safe_symbol = sanitize_symbol(symbol)
    try:
        depth = await market_depth_service.get_market_depth(safe_symbol, simulate=simulate)
        return depth
    except Exception as e:
        logger.error(f"Error fetching market depth for {safe_symbol}: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to fetch market depth for {safe_symbol}")


@router.get("/{symbol}/chartist")
async def get_stock_chartist_analysis(
    symbol: str,
    timeframe: str = Query("1d"),
    limit: int = Query(200, ge=40, le=500),
    current_user=Depends(get_current_user),
):
    """
    Automated Pro Chartist structural analysis: auto-trendlines, parallel channels,
    classical chart patterns, Fibonacci retracements/extensions, RSI/MACD divergences,
    Ichimoku/Squeeze/Donchian/CPR indicators, and Swing/Options biases.
    """
    from backend.services.chartist_engine import compute_chartist_analysis
    from backend.data.ingestion.nse_scraper import nse_scraper

    safe_symbol = sanitize_symbol(symbol)
    safe_tf = validate_timeframe(timeframe)
    cache_key = f"stocks:chartist:v1:{safe_symbol}:{safe_tf}:{limit}"
    cached = await cache_get(cache_key)
    if isinstance(cached, dict) and cached.get("symbol"):
        return cached

    candles = await market_data_service.fetch_candles(safe_symbol, safe_tf, limit=limit)
    if len(candles) < 30:
        raise HTTPException(status_code=422, detail="Insufficient candle history for chartist analysis")

    analysis = await run_in_ml_executor(compute_chartist_analysis, candles)
    payload = {"symbol": safe_symbol, "timeframe": safe_tf, **analysis}
    ttl = 60 if nse_scraper.is_market_open() else 1800
    await cache_set(cache_key, payload, ttl=ttl)
    return payload

