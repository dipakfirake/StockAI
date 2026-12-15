import asyncio
from datetime import datetime, time as dtime, timezone, timedelta
import uuid as uuid_lib

from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from backend.core.database import AsyncSessionLocal
from backend.core.logging_config import get_logger
from backend.core.market_hours import IST_TZ, get_current_ist_time, is_trading_day
from backend.models.paper_trade import PaperTrade
from backend.services.indicators import indicator_service
from backend.services.institutional_hunter import smc_engine
from backend.services.market_data import market_data_service
from backend.services.paper_trading import PaperTradingService

logger = get_logger(__name__)

# System User ID used for AI's own paper trading portfolio
AI_TRADER_ID = "00000000-0000-0000-0000-000000000000"
MAX_CAPITAL_PER_TRADE = 100000  # ₹1 Lakh virtual capital per trade
MAX_OPEN_POSITIONS = 4
MAX_POSITIONS_PER_SECTOR = 2      # U-129 sector concentration guardrail
MAX_DAILY_LOSSES = 2
MAX_DAILY_MTM_LOSS_INR = -2500.0  # U-130 daily combined loss circuit breaker
MAX_CANDIDATES_PER_SCAN = 8

SCAN_WINDOW_START = dtime(9, 20, 0)
SCAN_WINDOW_END = dtime(15, 25, 0)
ENTRY_WINDOW_START = dtime(9, 30, 0)
ENTRY_WINDOW_END = dtime(14, 15, 0)

# Dynamic sector cluster map for Auto-Trader concentration protection (`U-129`)
_AUTO_TRADER_SECTORS = {
    "ICICIBANK.NS": "BANK", "HDFCBANK.NS": "BANK", "SBIN.NS": "BANK", "AXISBANK.NS": "BANK",
    "KOTAKBANK.NS": "BANK", "BAJFINANCE.NS": "FINANCE", "FEDERALBNK.NS": "BANK",
    "CHOLAFIN.NS": "FINANCE", "INDUSINDBK.NS": "BANK", "BANKBARODA.NS": "BANK", "PNB.NS": "BANK",
    "TCS.NS": "IT", "INFY.NS": "IT", "HCLTECH.NS": "IT", "WIPRO.NS": "IT", "TECHM.NS": "IT",
    "MARUTI.NS": "AUTO", "M&M.NS": "AUTO", "TMPV.NS": "AUTO", "TMCV.NS": "AUTO", "BAJAJ-AUTO.NS": "AUTO",
    "RELIANCE.NS": "ENERGY", "ONGC.NS": "ENERGY", "NTPC.NS": "ENERGY", "POWERGRID.NS": "ENERGY",
    "SUNPHARMA.NS": "PHARMA", "DIVISLAB.NS": "PHARMA", "DRREDDY.NS": "PHARMA", "CIPLA.NS": "PHARMA",
    "TATASTEEL.NS": "METAL", "JSWSTEEL.NS": "METAL", "HINDALCO.NS": "METAL",
    "HAL.NS": "DEFENCE", "BEL.NS": "DEFENCE", "ZENTEC.NS": "DEFENCE",
    "LT.NS": "INFRA", "BHARTIARTL.NS": "TELECOM", "HINDUNILVR.NS": "FMCG", "ITC.NS": "FMCG",
    "TITAN.NS": "CONSUMER", "ASIANPAINT.NS": "CONSUMER", "TRENT.NS": "CONSUMER", "DIXON.NS": "CONSUMER",
}

_LAST_LOSS_COOLDOWN_UNTIL: datetime | None = None

# Liquid flagship Nifty universe validated across Walk-Forward folds (<= 50 bulk Fyers quote cap)
AUTO_TRADER_UNIVERSE = [
    "ICICIBANK.NS", "HDFCBANK.NS", "SBIN.NS", "AXISBANK.NS", "KOTAKBANK.NS", "BAJFINANCE.NS",
    "RELIANCE.NS", "TCS.NS", "INFY.NS", "HCLTECH.NS", "WIPRO.NS", "TECHM.NS",
    "MARUTI.NS", "M&M.NS", "LT.NS", "BHARTIARTL.NS", "SUNPHARMA.NS", "DIVISLAB.NS",
    "HINDUNILVR.NS", "ITC.NS", "TITAN.NS", "ASIANPAINT.NS", "TATASTEEL.NS", "ONGC.NS",
    "NTPC.NS", "POWERGRID.NS", "FEDERALBNK.NS", "ZENTEC.NS",
]


async def refresh_dynamic_auto_trader_universe(limit: int = 35) -> list[str]:
    """
    Build morning Auto-Trader universe from Top Bhavcopy liquid leaders + Intraday leaders (`U-128`),
    staying strictly inside Fyers single-call `<= 50` batch cap.
    """
    from backend.services.ml.intraday_engine import INTRADAY_ELIGIBLE_UNIVERSE
    merged = list(dict.fromkeys([*AUTO_TRADER_UNIVERSE[:20], *INTRADAY_ELIGIBLE_UNIVERSE]))
    try:
        from backend.data.ingestion.bhavcopy_service import bhavcopy_service
        funnel_items, _ = await asyncio.wait_for(
            bhavcopy_service.run_local_vectorized_funnel(limit=25, min_price=50.0, min_turnover_cr=15.0, min_bars=60),
            timeout=2.5,
        )
        leaders = [str(it["symbol"]) for it in (funnel_items or []) if isinstance(it, dict) and it.get("symbol")]
        if leaders:
            merged = list(dict.fromkeys([*leaders[:25], *AUTO_TRADER_UNIVERSE[:15]]))
    except Exception:
        pass
    return merged[:max(20, min(limit, 42))]


async def scan_preopen_ieop_shortlist(symbols: list[str]) -> list[dict]:
    """Pre-Open `09:07–09:14 IST` Equilibrium Order-Match scanner (`U-125`) via 1 bulk quote call."""
    try:
        quotes = await market_data_service.fetch_quotes_bulk(list(symbols)[:45])
        movers = []
        for sym, q in (quotes or {}).items():
            chg = float((q or {}).get("change_pct") or 0.0)
            if abs(chg) >= 1.25:
                movers.append({"symbol": sym, "gap_pct": round(chg, 2), "price": float((q or {}).get("price") or 0.0)})
        movers.sort(key=lambda x: abs(x["gap_pct"]), reverse=True)
        return movers[:10]
    except Exception:
        return []


def is_auto_trader_scan_window(now_ist: datetime | None = None) -> bool:
    """True only on valid NSE trading days within 09:20-15:25 IST."""
    now_ref = now_ist or get_current_ist_time()
    if now_ref.tzinfo is None:
        now_ref = now_ref.replace(tzinfo=IST_TZ)
    else:
        now_ref = now_ref.astimezone(IST_TZ)
    if not is_trading_day(now_ref.date()):
        return False
    return SCAN_WINDOW_START <= now_ref.time() <= SCAN_WINDOW_END


def is_entry_window_open(now_ist: datetime | None = None) -> bool:
    """True only during 09:30-14:15 IST to avoid opening chop and late-day EOD square-off risk."""
    now_ref = now_ist or get_current_ist_time()
    if now_ref.tzinfo is None:
        now_ref = now_ref.replace(tzinfo=IST_TZ)
    else:
        now_ref = now_ref.astimezone(IST_TZ)
    if not is_trading_day(now_ref.date()):
        return False
    return ENTRY_WINDOW_START <= now_ref.time() <= ENTRY_WINDOW_END


def _extract_macd_values(indicators: dict | None) -> tuple[float, float]:
    """Safely extract numeric (macd, signal) whether MACD is nested as a dict or scalar."""
    if not isinstance(indicators, dict):
        return 0.0, 0.0

    raw_macd = indicators.get("macd")
    if isinstance(raw_macd, dict):
        try:
            macd_val = float(raw_macd.get("macd") if raw_macd.get("macd") is not None else 0.0)
        except (TypeError, ValueError):
            macd_val = 0.0
        raw_sig = raw_macd.get("signal")
        if raw_sig is None:
            raw_sig = indicators.get("macd_signal")
        try:
            macd_sig = float(raw_sig if raw_sig is not None else 0.0)
        except (TypeError, ValueError):
            macd_sig = 0.0
        return macd_val, macd_sig

    try:
        macd_val = float(raw_macd if raw_macd is not None else 0.0)
    except (TypeError, ValueError):
        macd_val = 0.0

    raw_sig = indicators.get("macd_signal")
    try:
        macd_sig = float(raw_sig if raw_sig is not None else 0.0)
    except (TypeError, ValueError):
        macd_sig = 0.0

    return macd_val, macd_sig


def _parse_candle_ist_date(ts_raw) -> datetime | None:
    if isinstance(ts_raw, datetime):
        dt = ts_raw if ts_raw.tzinfo else ts_raw.replace(tzinfo=timezone.utc)
        return dt.astimezone(IST_TZ)
    if isinstance(ts_raw, str) and ts_raw:
        try:
            dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(IST_TZ)
        except ValueError:
            return None
    return None


def _compute_session_vwap(candles_15m: list[dict], fallback_vwap: float | None = None) -> float | None:
    """Compute cumulative today-only IST intraday VWAP across 15m session bars."""
    if not candles_15m:
        return fallback_vwap
    last_dt = _parse_candle_ist_date(candles_15m[-1].get("timestamp"))
    target_date = last_dt.date() if last_dt else None

    cum_pv = 0.0
    cum_vol = 0.0
    for bar in candles_15m:
        if target_date is not None:
            bar_dt = _parse_candle_ist_date(bar.get("timestamp"))
            if bar_dt is not None and bar_dt.date() != target_date:
                continue
        h = float(bar.get("high") or bar.get("close") or 0)
        l = float(bar.get("low") or bar.get("close") or 0)
        c = float(bar.get("close") or 0)
        v = float(bar.get("volume") or 0)
        if c > 0 and v > 0:
            cum_pv += ((h + l + c) / 3.0) * v
            cum_vol += v

    if cum_vol > 0:
        return round(cum_pv / cum_vol, 4)
    return fallback_vwap


def evaluate_intraday_setup(
    *,
    candles_15m: list[dict],
    indicators_15m: dict,
    smc_data: dict | None = None,
    market_regime: dict | None = None,
    allow_deep_bear_shorts: bool = True,
) -> dict | None:
    """
    Evaluate Walk-Forward verified Multi-Timeframe Pullback + Step-Ratchet setup:
    - Macro Regime (^NSEI > 20-EMA for BUY; deep bear <50/200-EMA for strict SELL)
    - Daily Trend + ADX >= 18 + Relative Strength >= -1% vs Nifty
    - Intraday Location: Unmitigated Daily FVG OR 15m Session VWAP pullback
    - 15m Price Action Trigger + Healthy RSI (40..66 BUY / 34..60 SELL) + Volume confirmation
    - Tight ATR-capped Stop-Loss (0.2%..1.5%) + 1.0R / 2.2R / 2.8R Two-Step Ratchet Ladder
    """
    if not candles_15m or len(candles_15m) < 5:
        return None

    smc_data = smc_data or {}
    market_regime = market_regime or {}
    daily_ctx = smc_data.get("daily_context") or {}
    has_daily_ctx = bool(daily_ctx)
    fvgs = smc_data.get("fvgs") or daily_ctx.get("fvgs") or []

    curr_candle = candles_15m[-1]
    prev_candle = candles_15m[-2]
    current_price = float(curr_candle.get("close") or 0)
    curr_open = float(curr_candle.get("open") or current_price)
    curr_vol = float(curr_candle.get("volume") or 0)
    prev_close = float(prev_candle.get("close") or 0)
    prev_open = float(prev_candle.get("open") or prev_close)
    prev_high = float(prev_candle.get("high") or prev_close)
    prev_low = float(prev_candle.get("low") or prev_close)
    if current_price <= 0:
        return None

    try:
        rsi_15m = float(50.0 if indicators_15m.get("rsi_14") is None else indicators_15m.get("rsi_14"))
    except (TypeError, ValueError):
        rsi_15m = 50.0
    ema9 = float(indicators_15m.get("ema_9") or current_price)
    ema21 = float(indicators_15m.get("ema_21") or current_price)
    atr_15m = float(indicators_15m.get("atr_14") or (current_price * 0.006))
    vol_sma = float(indicators_15m.get("vol_sma_20") or 0.0)
    vwap_15m = _compute_session_vwap(candles_15m, fallback_vwap=indicators_15m.get("vwap"))

    adx_val = float(daily_ctx.get("adx_14", 20.0)) if has_daily_ctx else 20.0
    if adx_val < 18.0:
        return None

    rs_excess = float(daily_ctx.get("rs_excess", 0.0))
    above_ema21 = bool(daily_ctx.get("above_ema21", True))
    above_ema50 = bool(daily_ctx.get("above_ema50", True))
    above_ema200 = bool(daily_ctx.get("above_ema200", True))

    regime_bull = bool(market_regime.get("bull20", True))
    regime_deep_bear = bool(market_regime.get("deep_bear", False))

    in_bull_fvg = any(
        f.get("type") == "bullish_fvg"
        and float(f.get("bottom", 0)) * 0.997 <= current_price <= float(f.get("top", 0)) * 1.003
        for f in fvgs
    )
    in_bear_fvg = any(
        f.get("type") == "bearish_fvg"
        and float(f.get("bottom", 0)) * 0.997 <= current_price <= float(f.get("top", 0)) * 1.003
        for f in fvgs
    )

    near_vwap_long = bool(
        vwap_15m
        and (vwap_15m * 0.997 <= current_price <= vwap_15m * 1.006)
        and (current_price >= ema21 or in_bull_fvg)
    )
    near_vwap_short = bool(
        vwap_15m
        and (vwap_15m * 0.994 <= current_price <= vwap_15m * 1.003)
        and (current_price <= ema21 or in_bear_fvg)
    )

    vol_ok = (curr_vol >= vol_sma * 1.15) if (vol_sma > 0 and curr_vol > 0) else True
    bull_candle = (
        (current_price > curr_open)
        and (current_price > prev_high or prev_close <= prev_open)
        and (ema9 >= ema21 * 0.999)
    )
    bear_candle = (
        (current_price < curr_open)
        and (current_price < prev_low or prev_close >= prev_open)
        and (ema9 <= ema21 * 1.001)
    )

    action = None
    stop = 0.0
    reason = ""

    if (
        regime_bull
        and ((not has_daily_ctx) or (above_ema21 and above_ema50 and rs_excess > -0.01))
        and (in_bull_fvg or near_vwap_long)
        and bull_candle
        and (40.0 <= rsi_15m <= 66.0)
        and (vol_ok or in_bull_fvg)
    ):
        swing_low = min(float(c.get("low", current_price)) for c in candles_15m[-7:]) * 0.9985
        atr_cap_sl = current_price - min(1.5 * atr_15m, current_price * 0.012)
        candidate_sl = max(swing_low, atr_cap_sl)
        risk_pct = (current_price - candidate_sl) / current_price
        if 0.002 <= risk_pct <= 0.015:
            action = "BUY"
            stop = round(candidate_sl, 2)
            reason = "Daily FVG POI + VWAP Momentum" if in_bull_fvg else "Daily Uptrend + 15m VWAP Pullback"

    elif (
        allow_deep_bear_shorts
        and regime_deep_bear
        and has_daily_ctx
        and (not above_ema50)
        and (not above_ema200)
        and rs_excess <= -0.015
        and (in_bear_fvg or near_vwap_short)
        and bear_candle
        and (34.0 <= rsi_15m <= 60.0)
        and (vol_ok or in_bear_fvg)
    ):
        swing_high = max(float(c.get("high", current_price)) for c in candles_15m[-7:]) * 1.0015
        atr_cap_sl = current_price + min(1.5 * atr_15m, current_price * 0.012)
        candidate_sl = min(swing_high, atr_cap_sl)
        risk_pct = (candidate_sl - current_price) / current_price
        if 0.002 <= risk_pct <= 0.015:
            action = "SELL"
            stop = round(candidate_sl, 2)
            reason = "Deep-Bear Short FVG/VWAP Breakdown"

    if not action:
        return None

    risk = abs(current_price - stop)
    sign = 1.0 if action == "BUY" else -1.0
    t1 = round(max(0.05, current_price + sign * (1.0 * risk)), 2)
    t2 = round(max(0.05, current_price + sign * (2.2 * risk)), 2)
    t3 = round(max(0.05, current_price + sign * (2.8 * risk)), 2)

    return {
        "action": action,
        "entry_price": round(current_price, 2),
        "stop_loss": stop,
        "target_1": t1,
        "target_2": t2,
        "target_3": t3,
        "reason": reason,
    }


def _select_proximal_candidates(
    universe_map: dict,
    quotes: dict,
    market_regime: dict,
    limit: int = MAX_CANDIDATES_PER_SCAN,
) -> list[tuple[str, dict]]:
    """Pre-filter candidates using a single batched quote map before polling 15m candles."""
    bull_mode = bool(market_regime.get("bull20", True))
    deep_bear = bool(market_regime.get("deep_bear", False))
    scored: list[tuple[float, str, dict]] = []

    for sym, entry in universe_map.items():
        q = quotes.get(sym) if isinstance(quotes, dict) else None
        ltp = float(q.get("price") or 0) if isinstance(q, dict) else 0.0
        ctx = entry.get("daily_context") if isinstance(entry, dict) and "daily_context" in entry else entry
        fvgs = entry.get("fvgs", []) if isinstance(entry, dict) else []

        if isinstance(ctx, dict) and "above_ema50" in ctx:
            if float(ctx.get("adx_14", 20.0)) < 18.0:
                continue
            bull_ok = bull_mode and ctx.get("above_ema21", True) and ctx.get("above_ema50", True) and ctx.get("rs_excess", 0.0) > -0.01
            bear_ok = deep_bear and (not ctx.get("above_ema50", True)) and (not ctx.get("above_ema200", True)) and ctx.get("rs_excess", 0.0) <= -0.015
            if not (bull_ok or bear_ok):
                continue

        dist_score = 0.025
        if ltp > 0:
            fvg_dists = [
                0.0 if float(f.get("bottom", 0)) * 0.997 <= ltp <= float(f.get("top", 0)) * 1.003
                else min(abs(ltp - float(f.get("bottom", ltp))), abs(ltp - float(f.get("top", ltp)))) / ltp
                for f in fvgs
            ]
            ref_price = float(ctx.get("last_price") or entry.get("last_price") or 0) if isinstance(entry, dict) else 0.0
            day_dist = abs(ltp - ref_price) / ref_price if ref_price > 0 else 0.01
            dist_score = min(min(fvg_dists) if fvg_dists else 0.05, day_dist)
            if dist_score > 0.035:
                continue

        payload = entry if ("fvgs" in entry or "daily_context" in entry) else {"fvgs": ctx.get("fvgs", []), "daily_context": ctx}
        scored.append((dist_score, sym, payload))

    scored.sort(key=lambda item: item[0])
    return [(sym, payload) for _, sym, payload in scored[:limit]]


async def check_existing_position(db: AsyncSession, symbol: str) -> bool:
    """Check if the AI already holds an open position in this stock."""
    result = await db.execute(
        select(func.count(PaperTrade.id)).where(
            PaperTrade.user_id == uuid_lib.UUID(AI_TRADER_ID),
            PaperTrade.symbol == symbol,
            PaperTrade.status == "OPEN",
        )
    )
    count = result.scalar() or 0
    return count > 0


async def count_open_positions(db: AsyncSession) -> int:
    """Return count of currently OPEN AI Auto-Trader positions."""
    result = await db.execute(
        select(func.count(PaperTrade.id)).where(
            PaperTrade.user_id == uuid_lib.UUID(AI_TRADER_ID),
            PaperTrade.status == "OPEN",
        )
    )
    return int(result.scalar() or 0)


async def count_sector_open_positions(db: AsyncSession, symbol: str) -> int:
    """Count open AI Auto-Trader positions in the same sector cluster (`U-129`)."""
    target_sec = _AUTO_TRADER_SECTORS.get(symbol, "OTHER")
    if target_sec == "OTHER":
        return 0
    res = await db.execute(
        select(PaperTrade.symbol).where(
            PaperTrade.user_id == uuid_lib.UUID(AI_TRADER_ID),
            PaperTrade.status == "OPEN",
        )
    )
    open_syms = [r[0] for r in res.all() if r and r[0]]
    return sum(1 for s in open_syms if _AUTO_TRADER_SECTORS.get(s, "OTHER") == target_sec)


async def check_daily_mtm_circuit_breaker(db: AsyncSession, now_ist: datetime | None = None) -> tuple[bool, float]:
    """Check combined today realized PnL + open memory-quote MTM against `MAX_DAILY_MTM_LOSS_INR` (`U-130`)."""
    now_ref = (now_ist or get_current_ist_time()).astimezone(IST_TZ)
    today_ist = now_ref.date()
    day_start_utc = datetime.combine(today_ist, dtime.min, tzinfo=IST_TZ).astimezone(timezone.utc) - timedelta(days=1)

    rows = (
        await db.execute(
            select(PaperTrade).where(
                PaperTrade.user_id == uuid_lib.UUID(AI_TRADER_ID),
                PaperTrade.opened_at >= day_start_utc,
            )
        )
    ).scalars().all()

    net_pnl_today = 0.0
    from backend.services.fyers_stream import get_fresh_memory_quote
    for tr in rows:
        if tr.status == "CLOSED" and tr.realized_pnl is not None:
            c_dt = tr.closed_at.astimezone(IST_TZ).date() if isinstance(tr.closed_at, datetime) else today_ist
            if c_dt == today_ist:
                net_pnl_today += float(tr.realized_pnl)
        elif tr.status == "OPEN" and tr.entry_price is not None:
            mq = get_fresh_memory_quote(tr.symbol, max_age_seconds=30.0)
            if mq and float(mq.get("price") or 0) > 0:
                px = float(mq["price"])
                mult = 1.0 if tr.direction == "BUY" else -1.0
                net_pnl_today += mult * (px - float(tr.entry_price)) * int(tr.quantity or 0)

    tripped = net_pnl_today <= MAX_DAILY_MTM_LOSS_INR
    return tripped, round(net_pnl_today, 2)


async def confirm_5m_trigger(symbol: str, action: str) -> bool:
    """Confirm 15m setup with clean 5m close alignment relative to VWAP/prev bar (`U-126`)."""
    try:
        bars_5m = await asyncio.wait_for(market_data_service.fetch_candles(symbol, "5m", limit=18), timeout=4.0)
        if not bars_5m or len(bars_5m) < 4:
            return True
        c_last = float(bars_5m[-1].get("close") or 0)
        o_last = float(bars_5m[-1].get("open") or c_last)
        c_prev = float(bars_5m[-2].get("close") or c_last)
        if c_last <= 0:
            return True
        if action == "BUY":
            return c_last >= o_last or c_last > c_prev
        if action == "SELL":
            return c_last <= o_last or c_last < c_prev
    except Exception:
        return True
    return True


async def count_daily_losses(db: AsyncSession, now_ist: datetime | None = None) -> int:
    """Count realized losing AI trades closed today (IST) for daily circuit-breaker protection."""
    now_ref = (now_ist or get_current_ist_time()).astimezone(IST_TZ)
    today_ist = now_ref.date()
    day_start_utc = datetime.combine(today_ist, dtime.min, tzinfo=IST_TZ).astimezone(timezone.utc) - timedelta(days=1)

    res = await db.execute(
        select(PaperTrade).where(
            PaperTrade.user_id == uuid_lib.UUID(AI_TRADER_ID),
            PaperTrade.status == "CLOSED",
            PaperTrade.realized_pnl < 0,
            PaperTrade.closed_at >= day_start_utc,
        )
    )
    losses = 0
    for tr in res.scalars().all():
        closed_raw = getattr(tr, "closed_at", None)
        if not isinstance(closed_raw, datetime):
            continue
        closed_utc = closed_raw if closed_raw.tzinfo else closed_raw.replace(tzinfo=timezone.utc)
        if closed_utc.astimezone(IST_TZ).date() == today_ist:
            losses += 1
    return losses


async def execute_smc_trade_if_confirmed(*args, **kwargs):
    """
    Multi-Timeframe Confirmation & Progressive Risk-Ratchet Execution.
    Supports positional (db, symbol, smc_data, is_enabled) and keyword invocation.
    Zero DB connection checkout unless a verified action requires trade execution.
    """
    db = kwargs.get("db")
    now_ist = kwargs.get("now_ist")
    enforce_entry_window = bool(kwargs.get("enforce_entry_window", False))
    market_regime = kwargs.get("market_regime")

    if len(args) == 4:
        db, symbol, smc_data, is_enabled = args
    elif len(args) == 3:
        symbol, smc_data, is_enabled = args
    else:
        symbol = kwargs.get("symbol")
        smc_data = kwargs.get("smc_data")
        is_enabled = kwargs.get("is_enabled", False)

    if enforce_entry_window and not is_entry_window_open(now_ist):
        return None

    try:
        smc_data = smc_data or {}
        fvgs = smc_data.get("fvgs", [])
        daily_ctx = smc_data.get("daily_context") or {}
        if not fvgs and not daily_ctx:
            return None

        candles_15m = await market_data_service.fetch_candles(symbol, "15m", limit=40)
        if not candles_15m or len(candles_15m) < 15:
            return None

        indicators_15m = indicator_service.compute_all(candles_15m) or {}
        regime = market_regime if market_regime is not None else smc_engine.get_market_regime()
        setup = evaluate_intraday_setup(
            candles_15m=candles_15m,
            indicators_15m=indicators_15m,
            smc_data=smc_data,
            market_regime=regime,
        )
        if not setup:
            return None

        action = setup["action"]
        current_price = setup["entry_price"]
        stop_val = setup["stop_loss"]
        t1 = setup["target_1"]
        t2 = setup["target_2"]
        t3 = setup["target_3"]

        if not is_enabled:
            from backend.api.websocket import broadcast_alert
            await broadcast_alert(
                {
                    "title": f"SMC Setup Confirmed: {action} {symbol}",
                    "message": f"{setup['reason']} | Entry ₹{current_price}, SL ₹{stop_val}, T1 ₹{t1} / T2 ₹{t2} / T3 ₹{t3}.",
                    "type": "info" if action == "BUY" else "warning",
                }
            )
            logger.info(f"🔔 [AutoTrader] Sent manual alert for {symbol}: {action} ({setup['reason']})")
            return setup

        async def _place(session: AsyncSession):
            global _LAST_LOSS_COOLDOWN_UNTIL
            now_ref_i = (now_ist or get_current_ist_time()).astimezone(IST_TZ)
            # Lunch lull guard (`11:45–13:15 IST`, `U-122`): skip low-conviction entries during chop window
            hm_now = now_ref_i.hour * 60 + now_ref_i.minute
            if enforce_entry_window and (11 * 60 + 45) <= hm_now <= (13 * 60 + 15):
                ind_rvol = float(indicators_15m.get("rvol") or 1.0)
                if ind_rvol < 1.35:
                    logger.debug(f"[AutoTrader] Skipping {symbol} during Lunch Lull chop window (RVOL={ind_rvol:.2f}).")
                    return None

            # Overnight Gap chase veto (`U-121`)
            if abs(float(smc_data.get("gap_pct", 0.0) or 0.0)) > 2.5 and action == "BUY":
                logger.info(f"[AutoTrader] Skipping {symbol} extreme gap >2.5% fade trap.")
                return None

            # 60-min cooldown after rapid consecutive losses (`U-130`)
            if _LAST_LOSS_COOLDOWN_UNTIL and now_ref_i < _LAST_LOSS_COOLDOWN_UNTIL:
                logger.warning(f"[AutoTrader] Active 60m chop-loss cooldown until {_LAST_LOSS_COOLDOWN_UNTIL.strftime('%H:%M')}.")
                return None

            if await check_existing_position(session, symbol):
                logger.debug(f"[AutoTrader] Skipping {symbol}, already have an OPEN position.")
                return None
            if await count_open_positions(session) >= MAX_OPEN_POSITIONS:
                logger.info(f"[AutoTrader] Skipping {symbol}, max concurrent positions ({MAX_OPEN_POSITIONS}) reached.")
                return None
            if await count_sector_open_positions(session, symbol) >= MAX_POSITIONS_PER_SECTOR:
                logger.info(f"[AutoTrader] Skipping {symbol}, sector cap ({MAX_POSITIONS_PER_SECTOR}) reached (`U-129`).")
                return None
            if await count_daily_losses(session, now_ist=now_ist) >= MAX_DAILY_LOSSES:
                logger.warning(f"[AutoTrader] Daily loss circuit breaker triggered ({MAX_DAILY_LOSSES} losses today). Skipping {symbol}.")
                _LAST_LOSS_COOLDOWN_UNTIL = now_ref_i + timedelta(minutes=60)
                return None
            mtm_tripped, day_mtm_val = await check_daily_mtm_circuit_breaker(session, now_ist=now_ist)
            if mtm_tripped:
                logger.warning(f"[AutoTrader] Daily MTM drawdown breaker triggered (₹{day_mtm_val:,.0f}). Skipping {symbol}.")
                return None

            # Optional 5m execution timing trigger (`U-126`) on live loop
            if db is None and not await confirm_5m_trigger(symbol, action):
                logger.debug(f"[AutoTrader] 5m execution timing not yet aligned for {symbol} {action}.")
                return None

            risk_per_share = max(0.5, abs(current_price - stop_val))
            max_risk_rupees = 1000.0  # 1% max risk per setup on ₹1L virtual equity
            risk_based_qty = int(max_risk_rupees / risk_per_share)
            capital_capped_qty = int(MAX_CAPITAL_PER_TRADE / current_price) if current_price > 0 else 0
            quantity = min(risk_based_qty, capital_capped_qty) if risk_based_qty > 0 else capital_capped_qty
            notional_val = quantity * current_price
            t1_spread_pct = abs(t1 - current_price) / max(1e-6, current_price)
            if quantity <= 0 or notional_val < 2500.0 or t1_spread_pct < 0.0075:
                logger.info(
                    f"[AutoTrader] Skipping {symbol}: notional ₹{notional_val:.0f} (< ₹2500) or T1 spread {t1_spread_pct*100:.2f}% (< 0.75%) too small for charges."
                )
                return None

            logger.info(f"🤖 [AutoTrader] Setup confirmed for {symbol}: {action} ({setup['reason']})")
            trade = await PaperTradingService.place_order(
                db=session,
                user_id=AI_TRADER_ID,
                symbol=symbol,
                direction=action,
                quantity=quantity,
                order_type="MARKET",
                product_type="INTRADAY",
                target_price=t2,
                stop_loss=stop_val,
                target_1=t1,
                target_2=t2,
                target_3=t3,
                trailing_enabled=True,
                strategy_name="INTRADAY_50PCT_T1_BE",
            )
            logger.info(
                f"✅ [AutoTrader] Executed {action} {symbol} qty={quantity} | "
                f"T1={t1}, T2={t2}, T3={t3}, SL={stop_val}"
            )
            return trade

        if db is not None:
            return await _place(db)
        async with AsyncSessionLocal() as local_db:
            res_trade = await _place(local_db)
            if res_trade is not None:
                await local_db.commit()
            return res_trade

    except Exception as e:
        logger.error(f"[AutoTrader] Error executing multi-timeframe check for {symbol}: {e}")
        return None


async def auto_trader_loop():
    """Background loop that monitors Daily trend/SMC zones within NSE hours and executes 15m setups."""
    logger.info("🤖 Starting AI Auto-Trader Daemon (Walk-Forward Step-Ratchet Engine)...")
    await asyncio.sleep(10)

    while True:
        try:
            now_ist = get_current_ist_time()
            if not is_auto_trader_scan_window(now_ist):
                logger.debug("[AutoTrader] Outside NSE session window (09:20-15:25 IST). Sleeping 5m.")
                await asyncio.sleep(300)
                continue

            is_enabled = False
            try:
                async with AsyncSessionLocal() as db:
                    from backend.models.settings import SystemSettings
                    settings_rows = (
                        await db.execute(select(SystemSettings).where(SystemSettings.key == "enable_auto_trader"))
                    ).scalars().all()
                    if settings_rows:
                        is_enabled = settings_rows[0].value.lower() == "true"
            except Exception as dbe:
                logger.debug(f"[AutoTrader] Error checking enable_auto_trader: {dbe}")

            if smc_engine.last_generated_date != now_ist.date() or not (smc_engine.get_daily_context() or smc_engine.get_watchlist()):
                dyn_universe = await refresh_dynamic_auto_trader_universe(limit=35)
                await smc_engine.generate_daily_watchlist(dyn_universe)

            if not is_entry_window_open(now_ist):
                logger.debug("[AutoTrader] Outside entry window (09:30-14:15 IST); monitoring fast WS exits only.")
                try:
                    from backend.services.fyers_stream import get_fresh_memory_quote
                    async with AsyncSessionLocal() as mdb:
                        open_rows = (
                            await mdb.execute(
                                select(PaperTrade).where(
                                    PaperTrade.user_id == uuid_lib.UUID(AI_TRADER_ID),
                                    PaperTrade.status == "OPEN",
                                )
                            )
                        ).scalars().all()
                        has_ws_tick = any(get_fresh_memory_quote(r.symbol, max_age_seconds=10.0) for r in open_rows)
                        if open_rows and has_ws_tick:
                            await PaperTradingService.evaluate_open_trades(mdb)
                            await mdb.commit()
                except Exception:
                    pass
                await asyncio.sleep(30)
                continue

            universe_map = {}
            watchlist = smc_engine.get_watchlist()
            daily_ctx_map = smc_engine.get_daily_context()
            for sym, ctx in daily_ctx_map.items():
                entry = {"daily_context": ctx, "fvgs": ctx.get("fvgs", []), "last_price": ctx.get("last_price", 0)}
                if sym in watchlist:
                    entry["fvgs"] = watchlist[sym].get("fvgs", entry["fvgs"])
                universe_map[sym] = entry
            for sym, w_entry in watchlist.items():
                if sym not in universe_map:
                    universe_map[sym] = w_entry

            if universe_map:
                scan_syms = list(universe_map.keys())[:45]
                quotes = await market_data_service.fetch_quotes_bulk(scan_syms)
                regime = smc_engine.get_market_regime()
                candidates = _select_proximal_candidates(universe_map, quotes, regime, limit=MAX_CANDIDATES_PER_SCAN)
                logger.info(
                    f"🤖 [AutoTrader] Mode={'AUTO' if is_enabled else 'ALERT'} | "
                    f"Bulk checked {len(scan_syms)} -> Polling 15m for {len(candidates)} proximal setups"
                )
                for symbol, smc_data in candidates:
                    await execute_smc_trade_if_confirmed(
                        symbol=symbol,
                        smc_data=smc_data,
                        is_enabled=is_enabled,
                        now_ist=now_ist,
                        enforce_entry_window=True,
                        market_regime=regime,
                    )
                    await asyncio.sleep(0.35)

        except asyncio.CancelledError:
            logger.info("🤖 Auto-Trader loop stopped.")
            break
        except Exception as e:
            logger.error(f"🤖 Auto-Trader loop error: {e}")

        # 30s sub-cycle WS/memory exit sweep (`U-132`), full 15m bar re-scan every 5 cycles (~150s)
        for _tick_idx in range(4):
            await asyncio.sleep(30)
            try:
                from backend.services.fyers_stream import get_fresh_memory_quote
                async with AsyncSessionLocal() as mdb:
                    open_rows = (
                        await mdb.execute(
                            select(PaperTrade).where(
                                PaperTrade.user_id == uuid_lib.UUID(AI_TRADER_ID),
                                PaperTrade.status == "OPEN",
                            )
                        )
                    ).scalars().all()
                    if open_rows and any(get_fresh_memory_quote(r.symbol, max_age_seconds=15.0) for r in open_rows):
                        await PaperTradingService.evaluate_open_trades(mdb)
                        await mdb.commit()
            except Exception:
                pass
