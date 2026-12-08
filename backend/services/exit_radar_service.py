"""
Module 2: Active Holding "Selling Is Near / Profit-Lock" Exit Radar Service.

Evaluates user OPEN positions (Paper Trades / Holdings) across 5 deterministic exit triggers
using a single batched quote sweep (API rate-limit compliant):
  1. Target Proximity (>= 85% toward T1/T2/T3 or target_price)
  2. Overbought/Oversold Climax Exhaustion (RSI >= 75 / <= 25 or > +2.5 ATR extension)
  3. Trailing Ratchet / Stop-Loss Cushion Breach (within 0.8% of SL / profit-lock floor)
  4. Moving-Average Structure Breakdown (price closes below 21-EMA after profitable run)
  5. Macro / Event Deterioration Warning
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.core.logging_config import get_logger
from backend.models.paper_trade import PaperTrade

logger = get_logger(__name__)


def evaluate_position_exit_proximity(
    *,
    symbol: str,
    direction: str,
    entry_price: float,
    current_price: float,
    stop_loss: Optional[float] = None,
    target_1: Optional[float] = None,
    target_2: Optional[float] = None,
    target_3: Optional[float] = None,
    target_price: Optional[float] = None,
    ratchet_stage: str = "INITIAL",
    indicators: Optional[Dict[str, Any]] = None,
    macro_crash_lock: bool = False,
) -> Dict[str, Any]:
    """Compute actionable Selling-Is-Near urgency score and guidance for an active holding."""
    if entry_price <= 0 or current_price <= 0:
        return {
            "symbol": symbol,
            "signal": "HOLD_TREND_INTACT",
            "urgency": "LOW",
            "score": 0,
            "reasons": [],
            "recommended_action": "Hold cleanly; waiting for valid live quote.",
        }

    dir_u = (direction or "BUY").upper()
    is_buy = dir_u == "BUY"
    pnl_pct = (((current_price - entry_price) / entry_price) if is_buy else ((entry_price - current_price) / entry_price)) * 100.0
    ind = indicators or {}

    reasons: List[str] = []
    urgency_score = 0
    signal = "HOLD_TREND_INTACT"

    # 1. Target Proximity Check (T3 -> T2 -> T1 / target_price)
    active_targets = [t for t in (target_1, target_2, target_3, target_price) if t and t > 0]
    next_target = None
    if active_targets:
        if is_buy:
            above = sorted(t for t in active_targets if t >= current_price * 0.995)
            next_target = above[0] if above else max(active_targets)
            if next_target > entry_price:
                progress = (current_price - entry_price) / max(0.01, next_target - entry_price)
                if progress >= 0.85:
                    urgency_score = max(urgency_score, 85 if progress >= 0.90 else 72)
                    signal = "BOOK_PROFIT_NEAR"
                    dist_pct = ((next_target - current_price) / current_price) * 100.0
                    reasons.append(f"Within {max(0.0, dist_pct):.1f}% of target ₹{next_target:.2f} ({progress * 100:.0f}% achieved)")
        else:
            below = sorted((t for t in active_targets if t <= current_price * 1.005), reverse=True)
            next_target = below[0] if below else min(active_targets)
            if next_target < entry_price:
                progress = (entry_price - current_price) / max(0.01, entry_price - next_target)
                if progress >= 0.85:
                    urgency_score = max(urgency_score, 85 if progress >= 0.90 else 72)
                    signal = "BOOK_PROFIT_NEAR"
                    dist_pct = ((current_price - next_target) / current_price) * 100.0
                    reasons.append(f"Within {max(0.0, dist_pct):.1f}% of target ₹{next_target:.2f} ({progress * 100:.0f}% achieved)")

    # 2. Climax Exhaustion (RSI extreme or > 2.5 ATR stretched above 21-EMA)
    rsi = ind.get("rsi_14")
    ema21 = ind.get("ema_21")
    atr = ind.get("atr_14")
    if rsi is not None:
        rsi_f = float(rsi)
        if (is_buy and rsi_f >= 75.0) or ((not is_buy) and rsi_f <= 25.0):
            urgency_score = max(urgency_score, 78)
            if signal == "HOLD_TREND_INTACT":
                signal = "EXHAUSTION_WARNING"
            reasons.append(f"Momentum climax exhaustion (RSI {rsi_f:.1f})")

    if ema21 and atr and float(ema21) > 0 and float(atr) > 0:
        ext_atr = (current_price - float(ema21)) / float(atr) if is_buy else (float(ema21) - current_price) / float(atr)
        if ext_atr >= 2.5 and pnl_pct > 1.0:
            urgency_score = max(urgency_score, 70)
            if signal == "HOLD_TREND_INTACT":
                signal = "EXHAUSTION_WARNING"
            reasons.append(f"Extended {ext_atr:.1f}x ATR from 21-EMA")
        elif ext_atr <= -0.35 and pnl_pct >= 1.5:
            # Post-profit structure breakdown below 21-EMA
            urgency_score = max(urgency_score, 80)
            signal = "STRUCTURE_BREAK_EXIT"
            reasons.append(f"Broke 21-EMA ₹{float(ema21):.2f} while protecting +{pnl_pct:.1f}% gain")

    # 3. Trailing Ratchet / Stop-Loss Cushion Near
    if stop_loss and stop_loss > 0:
        sl_gap_pct = ((current_price - stop_loss) / current_price * 100.0) if is_buy else ((stop_loss - current_price) / current_price * 100.0)
        if sl_gap_pct <= 0.8:
            urgency_score = max(urgency_score, 88)
            signal = "TRAIL_STOP_TIGHT"
            reasons.append(f"Price within {max(0.0, sl_gap_pct):.2f}% of Stop-Loss ₹{stop_loss:.2f} ({ratchet_stage})")

    # 4. Macro Crash Shock while holding unrealized gains
    if macro_crash_lock and pnl_pct > 0.5:
        urgency_score = max(urgency_score, 82)
        if signal == "HOLD_TREND_INTACT":
            signal = "MACRO_CRASH_PROTECT"
        reasons.append(f"Macro Crash Lock active — lock open +{pnl_pct:.1f}% profit")

    urgency = "HIGH" if urgency_score >= 78 else ("MEDIUM" if urgency_score >= 55 else "LOW")
    if urgency == "HIGH" and signal == "BOOK_PROFIT_NEAR":
        advice = f"SELLING NEAR: Book partial profit or tighten trailing SL above ₹{stop_loss or entry_price:.2f} near target ₹{next_target or current_price:.2f}."
    elif urgency in ("HIGH", "MEDIUM") and reasons:
        advice = f"EXIT ALERT ({signal}): {reasons[0]}. Consider booking profits or tightening stop-loss."
    else:
        advice = "Trend structure intact; continue riding trailing ratchet plan."

    return {
        "symbol": symbol,
        "direction": dir_u,
        "entry_price": round(entry_price, 2),
        "current_price": round(current_price, 2),
        "unrealized_pnl_pct": round(pnl_pct, 2),
        "next_target": round(next_target, 2) if next_target else None,
        "stop_loss": round(stop_loss, 2) if stop_loss else None,
        "ratchet_stage": ratchet_stage,
        "signal": signal,
        "urgency": urgency,
        "score": int(urgency_score),
        "reasons": reasons,
        "recommended_action": advice,
    }


async def build_user_exit_radar(db: AsyncSession, user_id) -> Dict[str, Any]:
    """Scan all OPEN positions for a user in 1 bulk quote call and rank Selling-Is-Near alerts."""
    from backend.services.indicators import indicator_service
    from backend.services.market_data import market_data_service

    res = await db.execute(
        select(PaperTrade).where(PaperTrade.user_id == user_id, PaperTrade.status == "OPEN")
    )
    open_trades = list(res.scalars().all())
    if not open_trades:
        return {"open_count": 0, "selling_near_count": 0, "items": []}

    symbols = sorted({t.symbol for t in open_trades if t.symbol})
    quotes = {}
    try:
        quotes = await market_data_service.fetch_quotes_bulk(symbols[:45])
    except Exception as exc:
        logger.debug("Exit radar bulk quote error: %s", exc)

    # Prefetch daily candles once from Bhavcopy DB + bounded Semaphore(4) fallback (zero N+1 loops)
    candles_by_sym: Dict[str, List[dict]] = {}
    try:
        from backend.data.ingestion.bhavcopy_service import bhavcopy_service
        candles_by_sym = await asyncio.wait_for(
            bhavcopy_service.prefetch_local_daily_candles(symbols[:45], min_bars=45, max_stale_days=7),
            timeout=2.0,
        ) or {}
    except Exception:
        candles_by_sym = {}

    missing_syms = [s for s in symbols[:45] if len(candles_by_sym.get(s) or []) < 20]
    if missing_syms:
        sem = asyncio.Semaphore(4)
        async def _load_miss(sym: str):
            async with sem:
                try:
                    c = await asyncio.wait_for(market_data_service.fetch_candles(sym, "1d", limit=60), timeout=6.0)
                    if c:
                        candles_by_sym[sym] = c
                except Exception:
                    pass
        await asyncio.gather(*[_load_miss(s) for s in missing_syms], return_exceptions=True)

    # Check cached macro regime lock without external calls
    macro_crash_lock = False
    try:
        from backend.core.cache import cache_get
        reg = await cache_get("market:regime:v3")
        if isinstance(reg, dict) and (
            bool(reg.get("crash_lock_active"))
            or str(reg.get("regime", "")).upper() in ("BEAR_CRASH", "SEVERE_CRASH", "HIGH_VOL_CRASH")
        ):
            macro_crash_lock = True
    except Exception:
        macro_crash_lock = False

    items: List[Dict[str, Any]] = []
    for trade in open_trades:
        q = quotes.get(trade.symbol) or {}
        cmp_p = float(q.get("price") or trade.entry_price or 0.0)
        entry_p = float(trade.entry_price or cmp_p or 0.0)
        indicators: Dict[str, Any] = {}
        try:
            candles = candles_by_sym.get(trade.symbol) or []
            if candles and len(candles) >= 20:
                indicators = indicator_service.compute_all(candles) or {}
        except Exception:
            indicators = {}

        ev = evaluate_position_exit_proximity(
            symbol=trade.symbol,
            direction=trade.direction,
            entry_price=entry_p,
            current_price=cmp_p,
            stop_loss=float(trade.stop_loss) if trade.stop_loss is not None else None,
            target_1=float(trade.target_1) if trade.target_1 is not None else None,
            target_2=float(trade.target_2) if trade.target_2 is not None else None,
            target_3=float(trade.target_3) if trade.target_3 is not None else None,
            target_price=float(trade.target_price) if trade.target_price is not None else None,
            ratchet_stage=str(getattr(trade, "ratchet_stage", "INITIAL") or "INITIAL"),
            indicators=indicators,
            macro_crash_lock=macro_crash_lock,
        )
        ev["trade_id"] = str(trade.id)
        items.append(ev)

    items.sort(key=lambda x: (x["score"], abs(x["unrealized_pnl_pct"])), reverse=True)
    selling_near = sum(1 for it in items if it["urgency"] in ("HIGH", "MEDIUM"))
    return {
        "open_count": len(items),
        "selling_near_count": selling_near,
        "items": items,
    }
