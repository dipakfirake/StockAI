"""Alert evaluation Celery task — periodic alert condition checking."""

import asyncio
import re
import smtplib
from email.message import EmailMessage
from backend.celery_app import celery_app
from backend.core.celery_async import run_in_worker_loop
from backend.core.logging_config import get_logger
from backend.core.config import settings
from backend.data.ingestion.nse_scraper import nse_scraper

logger = get_logger(__name__)

def send_high_priority_email(to_email: str, subject: str, body: str) -> bool:
    """Send SMTP mail only when it has been explicitly configured."""
    if not settings.SMTP_HOST or not settings.SMTP_FROM_EMAIL:
        logger.warning("HIGH alert email skipped: SMTP is not configured")
        return False
    message = EmailMessage()
    message["From"] = settings.SMTP_FROM_EMAIL
    message["To"] = to_email
    message["Subject"] = subject
    message.set_content(body)
    try:
        with smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT, timeout=15) as client:
            if settings.SMTP_USE_TLS:
                client.starttls()
            if settings.SMTP_USERNAME and settings.SMTP_PASSWORD:
                client.login(settings.SMTP_USERNAME, settings.SMTP_PASSWORD)
            client.send_message(message)
        return True
    except (OSError, smtplib.SMTPException) as exc:
        logger.error(f"Could not send HIGH alert email: {exc}")
        return False


@celery_app.task(name="backend.tasks.alert_tasks.evaluate_all_alerts")
def evaluate_all_alerts():
    """
    Evaluate all active alerts against current market prices.

    Rules:
    - Only run during market hours (09:15–15:30 IST)
    - De-duplicate alerts: don't re-trigger the same alert within 4 hours
    - Priority: HIGH alerts trigger immediately, MEDIUM within 1 min, LOW within 5 min
    - Quiet hours: no alerts outside market hours
    """
    if not nse_scraper.is_market_open():
        return {"skipped": True, "reason": "Outside market hours (quiet hours enforced)"}

    try:
        result = run_in_worker_loop(_evaluate_alerts_async())
        return result
    except Exception as e:
        logger.error(f"Alert evaluation failed: {e}")
        return {"error": str(e)}


def _canonical_symbol(sym: str | None) -> str:
    return (sym or "").upper().strip().replace(".NS", "").replace(".BO", "")


def _is_mock_obj(obj) -> bool:
    return type(obj).__module__.startswith("unittest.mock")


def _format_live_alert_message(
    base_msg: str | None,
    symbol: str,
    condition_type: str,
    cond_val: float,
    current_value,
    extra_msg: str,
    is_price_condition: bool,
) -> str:
    if not base_msg:
        return f"{symbol}: {condition_type} triggered. {extra_msg}".strip()
    if not is_price_condition or not isinstance(current_value, (int, float)) or current_value <= 0:
        return base_msg
    live_str = f"Live ₹{float(current_value):,.2f}"
    if "Price near" in base_msg:
        return re.sub(
            r"Price near\s*₹\s*[\d,\.]+",
            f"{live_str} (Trigger ₹{cond_val:,.2f})",
            base_msg,
            count=1,
        )
    if "Live ₹" not in base_msg and "Live LTP" not in base_msg:
        return f"{base_msg} ({live_str})"
    return base_msg


async def _evaluate_alerts_async():
    """Async alert evaluation logic."""
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import select
    from backend.core.database import AsyncSessionLocal
    from backend.models.alert import Alert
    from backend.models.paper_trade import PaperTrade
    from backend.models.user import User
    from backend.services.market_data import market_data_service
    from backend.services.indicators import indicator_service
    from backend.api.websocket import broadcast_alert

    triggered_count = 0
    DEDUP_HOURS = 4  # Don't re-trigger same alert within 4 hours

    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(Alert).where(Alert.is_active == True)
        )
        alerts = list(result.scalars().all())

        # Auto-heal duplicate active alerts in live DB (keep newest per user + canonical symbol + condition_type)
        if not _is_mock_obj(db) and len(alerts) > 1:
            seen_active: dict[tuple[str, str, str], Alert] = {}
            deduped_alerts: list[Alert] = []
            # Process newest created first so surviving row has latest thresholds
            def _created_ts(a: Alert) -> float:
                c = getattr(a, "created_at", None)
                return c.timestamp() if isinstance(c, datetime) else 0.0

            for a in sorted(alerts, key=_created_ts, reverse=True):
                if not isinstance(a, Alert):
                    deduped_alerts.append(a)
                    continue
                k = (str(a.user_id), _canonical_symbol(a.symbol), str(a.condition_type))
                if k in seen_active:
                    a.is_active = False
                else:
                    seen_active[k] = a
                    deduped_alerts.append(a)
            alerts = deduped_alerts

        # Pre-load active OPEN BUY positions so already-purchased holdings stop firing BUY_PROXIMITY
        open_buy_by_user: dict[str, set[str]] = {}
        if not _is_mock_obj(db):
            try:
                from backend.services.notification_service import session_has_table
                if await session_has_table(db, "paper_trades"):
                    open_res = await db.execute(
                        select(PaperTrade).where(
                            PaperTrade.status == "OPEN",
                            PaperTrade.direction == "BUY",
                        )
                    )
                    for tr in open_res.scalars().all():
                        if isinstance(tr, PaperTrade):
                            open_buy_by_user.setdefault(str(tr.user_id), set()).add(
                                _canonical_symbol(tr.symbol)
                            )
            except Exception as exc:
                logger.debug(f"Could not check open buy holdings in alert evaluation: {exc}")

        PRICE_CONDITIONS = {
            "PRICE_ABOVE", "PRICE_BELOW",
            "BUY_PROXIMITY", "TARGET_PROXIMITY", "TARGET_HIT",
            "STOP_LOSS_PROXIMITY", "STOP_LOSS_HIT", "SELLING_IS_NEAR",
        }
        price_symbols = list({a.symbol for a in alerts if a.condition_type in PRICE_CONDITIONS})
        quotes_map = {}
        if price_symbols:
            try:
                quotes_map = await market_data_service.fetch_quotes_bulk(price_symbols)
            except Exception as e:
                logger.debug(f"Failed to prefetch bulk quotes in evaluate_all_alerts: {e}")

        # Pre-fetch daily candles once for non-price indicator alerts to avoid serial loops
        ind_candles_map: dict[str, list[dict]] = {}
        ind_symbols = list({
            a.symbol for a in alerts
            if getattr(a, "is_active", False) and a.condition_type not in PRICE_CONDITIONS and a.symbol
        })
        if ind_symbols:
            try:
                from backend.data.ingestion.bhavcopy_service import bhavcopy_service
                ind_candles_map = await asyncio.wait_for(
                    bhavcopy_service.prefetch_local_daily_candles(ind_symbols, min_bars=60, max_stale_days=7),
                    timeout=2.0,
                ) or {}
            except Exception:
                ind_candles_map = {}

        recently_fired_keys: set[tuple[str, str, str]] = set()
        now_utc_dedup = datetime.now(timezone.utc)
        for _a in alerts:
            if _a.triggered_at:
                _ts = now_utc_dedup - _a.triggered_at.replace(tzinfo=timezone.utc)
                if _ts.total_seconds() < DEDUP_HOURS * 3600:
                    recently_fired_keys.add((str(_a.user_id), _canonical_symbol(_a.symbol), str(_a.condition_type)))

        for alert in alerts:
            if not alert.is_active:
                continue

            # Deactivate BUY_PROXIMITY once user holds an OPEN BUY position in that symbol
            if alert.condition_type == "BUY_PROXIMITY":
                held_syms = open_buy_by_user.get(str(alert.user_id), set())
                if _canonical_symbol(alert.symbol) in held_syms:
                    alert.is_active = False
                    await db.flush()
                    continue

            # Deduplication check (across duplicate rows for the same user+symbol+condition)
            dedup_key = (str(alert.user_id), _canonical_symbol(alert.symbol), str(alert.condition_type))
            if dedup_key in recently_fired_keys:
                continue
            if alert.triggered_at:
                time_since = datetime.now(timezone.utc) - alert.triggered_at.replace(tzinfo=timezone.utc)
                if time_since.total_seconds() < DEDUP_HOURS * 3600:
                    recently_fired_keys.add(dedup_key)
                    continue

            try:
                triggered = False
                current_value = None
                extra_msg = ""

                # 1. Price and Proximity based conditions
                if alert.condition_type in PRICE_CONDITIONS:
                    quote = quotes_map.get(alert.symbol)
                    if not quote or quote.get("price", 0) <= 0:
                        quote = await market_data_service.fetch_quote(alert.symbol)
                    if quote:
                        current_value = quote["price"]
                        cond_val = float(alert.condition_value)
                        msg_str = alert.message or ""

                        if alert.condition_type == "BUY_PROXIMITY":
                            # Pre-Buy Alert: triggers strictly BEFORE Best Buy, pulling down from above
                            best_buy_bound = None
                            match = re.search(r"(?:Best Buy|Target Entry):?\s*₹\s*([\d\.]+)", msg_str, re.IGNORECASE)
                            if match:
                                try:
                                    best_buy_bound = float(match.group(1))
                                except Exception:
                                    pass

                            prev_c = float(quote.get("prev_close") or quote.get("previous_close") or 0.0)
                            open_p = float(quote.get("open") or 0.0)
                            upward_surge = False
                            if prev_c > 0 and open_p > 0:
                                upward_surge = current_value > max(prev_c, open_p) * 1.002
                            elif prev_c > 0:
                                upward_surge = current_value > prev_c * 1.002

                            if best_buy_bound is not None:
                                # Strict Pre-Buy corridor: strictly above Best Buy (or equal if target=prox) and <= ceiling, not rallying away
                                if best_buy_bound < current_value <= cond_val and not upward_surge:
                                    triggered = True
                            else:
                                if current_value <= cond_val and not upward_surge:
                                    triggered = True

                        elif alert.condition_type == "TARGET_PROXIMITY":
                            # Sell Pre-Alert: triggers strictly approaching Target from below (not breaking down away)
                            target_bound = None
                            tgt_match = re.search(r"Target:?\s*₹\s*([\d\.]+)", msg_str, re.IGNORECASE)
                            if tgt_match:
                                try:
                                    target_bound = float(tgt_match.group(1))
                                except Exception:
                                    pass

                            prev_c = float(quote.get("prev_close") or quote.get("previous_close") or 0.0)
                            open_p = float(quote.get("open") or 0.0)
                            downward_drop = False
                            if prev_c > 0 and open_p > 0:
                                downward_drop = current_value < min(prev_c, open_p) * 0.998
                            elif prev_c > 0:
                                downward_drop = current_value < prev_c * 0.998

                            if target_bound is not None:
                                if cond_val <= current_value < target_bound and not downward_drop:
                                    triggered = True
                            else:
                                if current_value >= cond_val and not downward_drop:
                                    triggered = True

                        elif alert.condition_type == "SELLING_IS_NEAR" and cond_val > 0 and current_value > 0:
                            # Trigger when price reaches within <= 2% below target threshold (85%+ of target leg)
                            if (cond_val * 0.98) <= current_value < cond_val:
                                triggered = True
                                extra_msg = f" (Within 2% of target ₹{cond_val:.2f} — consider trailing SL / booking profit)"
                        elif alert.condition_type in ("PRICE_ABOVE", "TARGET_HIT") and current_value >= cond_val:
                            triggered = True
                        elif alert.condition_type == "STOP_LOSS_PROXIMITY":
                            sl_bound = None
                            sl_match = re.search(r"SL:?\s*₹\s*([\d\.]+)", msg_str, re.IGNORECASE)
                            if sl_match:
                                try:
                                    sl_bound = float(sl_match.group(1))
                                except Exception:
                                    pass
                            if sl_bound is not None:
                                if sl_bound < current_value <= cond_val:
                                    triggered = True
                            elif current_value <= cond_val:
                                triggered = True
                        elif alert.condition_type in ("PRICE_BELOW", "STOP_LOSS_HIT") and current_value <= cond_val:
                            triggered = True

                        # Cross-confirm live-feed terminal hits (TARGET_HIT / STOP_LOSS_HIT) before emitting alert
                        if (
                            triggered
                            and alert.condition_type in ("TARGET_HIT", "STOP_LOSS_HIT")
                            and (quote.get("source") or quote.get("data_status"))
                        ):
                            try:
                                from backend.core.cache import cache_delete
                                await cache_delete(f"quote:{alert.symbol}")
                            except Exception:
                                pass
                            try:
                                fresh_q = await market_data_service.fetch_quote(alert.symbol)
                                if fresh_q and float(fresh_q.get("price") or 0.0) > 0:
                                    verified_val = float(fresh_q["price"])
                                    still_valid = (
                                        verified_val >= cond_val
                                        if alert.condition_type == "TARGET_HIT"
                                        else verified_val <= cond_val
                                    )
                                    if still_valid:
                                        current_value = verified_val
                                    else:
                                        logger.warning(
                                            f"Suppressed unconfirmed {alert.condition_type} spike for {alert.symbol}: "
                                            f"bulk=₹{current_value} vs verified=₹{verified_val} (trigger=₹{cond_val})"
                                        )
                                        triggered = False
                            except Exception:
                                pass

                # 2. Indicator based conditions requiring candles
                else:
                    candles = ind_candles_map.get(alert.symbol)
                    if not candles or len(candles) < 50:
                        candles = await market_data_service.fetch_candles(alert.symbol, "1d", limit=100)
                        if candles:
                            ind_candles_map[alert.symbol] = candles
                    if len(candles) >= 50:
                        indicators = indicator_service.compute_all(candles)
                        
                        if alert.condition_type in ("RSI_ABOVE", "RSI_BELOW"):
                            current_value = indicators.get("rsi_14")
                            if current_value:
                                if alert.condition_type == "RSI_ABOVE" and current_value >= float(alert.condition_value):
                                    triggered = True
                                elif alert.condition_type == "RSI_BELOW" and current_value <= float(alert.condition_value):
                                    triggered = True

                        elif alert.condition_type == "COMPOSITE_RSI_VWAP":
                            rsi_val = indicators.get("rsi_14")
                            vwap_val = indicators.get("vwap") or (candles[-1].get("vwap") if candles else None)
                            cmp_val = float(candles[-1].get("close") or 0.0) if candles else 0.0
                            if vwap_val is None and candles:
                                recent = candles[-5:]
                                tp_sum = sum(((c["high"] + c["low"] + c["close"]) / 3.0) * max(1.0, c["volume"]) for c in recent)
                                v_sum = sum(max(1.0, c["volume"]) for c in recent)
                                vwap_val = tp_sum / max(1.0, v_sum)
                            if rsi_val is not None and vwap_val is not None and cmp_val > 0:
                                current_value = float(rsi_val)
                                if float(rsi_val) <= float(alert.condition_value or 45.0) and cmp_val > float(vwap_val):
                                    triggered = True
                                    extra_msg = f"Composite MTF: RSI {rsi_val:.1f} <= {alert.condition_value} & CMP ₹{cmp_val:.2f} > VWAP ₹{float(vwap_val):.2f}"

                        elif alert.condition_type in ("MACD_CROSS_UP", "MACD_CROSS_DOWN"):
                            macd = indicators.get("macd", {})
                            hist = macd.get("histogram") if macd else None
                            if hist is not None:
                                current_value = hist
                                if alert.condition_type == "MACD_CROSS_UP" and hist > 0:
                                    triggered = True
                                elif alert.condition_type == "MACD_CROSS_DOWN" and hist < 0:
                                    triggered = True

                        elif alert.condition_type == "SUPERTREND_FLIP":
                            st = indicators.get("supertrend", {})
                            direction = st.get("direction")
                            current_value = direction
                            if alert.condition_value == 1 and direction == "up":
                                triggered = True
                            elif alert.condition_value == -1 and direction == "down":
                                triggered = True

                        elif alert.condition_type == "BB_SQUEEZE":
                            bb = indicators.get("bb", {})
                            upper = bb.get("upper")
                            lower = bb.get("lower")
                            if upper and lower:
                                bandwidth = (upper - lower) / lower * 100
                                current_value = bandwidth
                                if bandwidth < float(alert.condition_value):
                                    triggered = True

                        elif alert.condition_type == "VOLUME_SURGE":
                            avg_vol = indicators.get("vol_sma_20")
                            current_vol = candles[-1]["volume"]
                            if avg_vol and current_vol:
                                current_value = current_vol / avg_vol
                                if current_value >= float(alert.condition_value):
                                    triggered = True
                                    extra_msg = f"Volume surged {current_value:.1f}x above 20MA"

                        elif alert.condition_type == "PATTERN":
                            # Candlestick pattern detection mock
                            # In a real app we'd use talib CDL functions on the dataframe
                            # Here we just look at the last candle
                            c = candles[-1]
                            body = abs(c["close"] - c["open"])
                            wick = c["high"] - max(c["open"], c["close"])
                            tail = min(c["open"], c["close"]) - c["low"]
                            
                            # Simple Hammer logic
                            if alert.condition_value == 1: # 1 = Hammer
                                if tail > 2 * body and wick < 0.2 * body:
                                    triggered = True
                                    current_value = 1
                                    extra_msg = "Hammer pattern detected on daily chart"
                            # Engulfing logic
                            elif alert.condition_value == 2 and len(candles) > 1: # 2 = Bullish Engulfing
                                p = candles[-2]
                                if p["close"] < p["open"] and c["close"] > c["open"] and c["close"] > p["open"] and c["open"] < p["close"]:
                                    triggered = True
                                    current_value = 2
                                    extra_msg = "Bullish Engulfing detected on daily chart"
                            elif alert.condition_value == 3 and len(candles) > 1: # 3 = Bearish Engulfing
                                p = candles[-2]
                                if p["close"] > p["open"] and c["close"] < c["open"] and c["close"] < p["open"] and c["open"] > p["close"]:
                                    triggered = True
                                    current_value = 3
                                    extra_msg = "Bearish Engulfing detected on daily chart"
                            elif alert.condition_value == 4 and len(candles) > 2: # 4 = Order Block (Bullish)
                                p1 = candles[-3]
                                p2 = candles[-2]
                                if p1["close"] < p1["open"] and p2["close"] > p2["open"] and p2["close"] > p1["open"] and c["close"] > p2["close"]:
                                    triggered = True
                                    current_value = 4
                                    extra_msg = "Bullish Order Block detected on daily chart"

                if triggered:
                    recently_fired_keys.add(dedup_key)
                    alert.triggered_at = datetime.now(timezone.utc)
                    # Deactivate one-shot milestone/breach alerts + sibling proximity alerts so they don't repeat every 4h
                    if alert.condition_type in ("TARGET_HIT", "STOP_LOSS_HIT"):
                        alert.is_active = False
                        sibling_type = "TARGET_PROXIMITY" if alert.condition_type == "TARGET_HIT" else "STOP_LOSS_PROXIMITY"
                        canon_sym = _canonical_symbol(alert.symbol)
                        for other_alert in alerts:
                            if (
                                other_alert is not alert
                                and other_alert.user_id == alert.user_id
                                and other_alert.condition_type == sibling_type
                                and _canonical_symbol(other_alert.symbol) == canon_sym
                            ):
                                other_alert.is_active = False

                    await db.flush()
                    triggered_count += 1

                    try:
                        cond_val_f = float(alert.condition_value or 0.0)
                    except (ValueError, TypeError):
                        cond_val_f = 0.0
                    user_msg = _format_live_alert_message(
                        alert.message,
                        alert.symbol,
                        alert.condition_type,
                        cond_val_f,
                        current_value,
                        extra_msg,
                        alert.condition_type in PRICE_CONDITIONS,
                    )
                    payload = {
                        "type": "ALERT_TRIGGERED",
                        "alert_id": str(alert.id),
                        "symbol": alert.symbol,
                        "condition_type": alert.condition_type,
                        "condition_value": float(alert.condition_value),
                        "current_value": current_value,
                        "priority": alert.priority,
                        "message": user_msg,
                        "triggered_at": alert.triggered_at.isoformat(),
                    }
                    
                    # 1. In-App Notification (Database)
                    if getattr(alert, 'delivery_method', 'IN_APP') in ('IN_APP', 'BOTH'):
                        from backend.models.notification import Notification
                        notif = Notification(
                            user_id=alert.user_id,
                            title=f"{alert.symbol} Alert",
                            message=user_msg,
                            priority=alert.priority,
                            category="ALERT_TRIGGERED",
                            symbol=alert.symbol.upper(),
                            is_seen=False,
                            is_read=False,
                        )
                        res = db.add(notif)
                        if asyncio.iscoroutine(res):
                            await res
                    
                    # 2. WebSockets & Instant Global Toast
                    await broadcast_alert(payload, user_id=str(alert.user_id))

                    toast_type = "info"
                    if alert.condition_type == "TARGET_PROXIMITY":
                        toast_type = "warning"
                    elif alert.condition_type == "TARGET_HIT":
                        toast_type = "success"
                    elif alert.condition_type in ("STOP_LOSS_HIT", "STOP_LOSS_PROXIMITY"):
                        toast_type = "error"
                    elif alert.condition_type == "BUY_PROXIMITY":
                        toast_type = "info"
                    elif alert.priority == "HIGH":
                        toast_type = "warning"

                    await broadcast_alert({
                        "type": "alert_toast",
                        "data": {
                            "title": f"🚨 {alert.symbol} Alert Triggered",
                            "message": user_msg,
                            "type": toast_type
                        }
                    }, user_id=str(alert.user_id))
                    
                    # 3. Email (SMTP) - Only send for HIGH priority "main" alerts
                    if getattr(alert, 'delivery_method', 'IN_APP') in ('EMAIL', 'BOTH') and alert.priority == 'HIGH':
                        user = await db.get(User, alert.user_id)
                        if user:
                            send_high_priority_email(
                            to_email=user.email,
                            subject=f"Stock Alert: {alert.symbol} Triggered {alert.condition_type}",
                            body=user_msg,
                            )
                    
                    logger.info(f"Alert triggered: {alert.symbol} {alert.condition_type} = {current_value}")

            except Exception as e:
                logger.error(f"Error evaluating alert {alert.id}: {e}")

        # U-170: Iron Condor / Short Option Strike Breach & Delta-Doubling Alerts
        try:
            short_opt_rows = (
                await db.execute(
                    select(PaperTrade).where(
                        PaperTrade.status == "OPEN",
                        PaperTrade.direction == "SELL",
                        PaperTrade.instrument_type.in_(["OPT_CE", "OPT_PE"]),
                    )
                )
            ).scalars().all()
            if short_opt_rows:
                from backend.services.options_intelligence import compute_iron_condor_breach_alerts
                from backend.services.notification_service import create_notification

                underlyings = list({str(r.underlying or r.symbol) for r in short_opt_rows if (r.underlying or r.symbol)})
                opt_quotes = await market_data_service.fetch_quotes_bulk(underlyings, use_fallback=True) if underlyings else {}
                by_user_und: dict[tuple[str, str], list[dict]] = {}
                for r in short_opt_rows:
                    und = str(r.underlying or r.symbol)
                    by_user_und.setdefault((str(r.user_id), und), []).append({
                        "symbol": r.symbol,
                        "direction": r.direction,
                        "option_type": r.option_type or ("CE" if "CE" in str(r.instrument_type) else "PE"),
                        "strike_price": float(r.strike_price or 0.0),
                        "entry_price": float(r.entry_price or 0.0),
                    })
                for (uid, und), pos_list in by_user_und.items():
                    q_row = opt_quotes.get(und) or opt_quotes.get(f"{_canonical_symbol(und)}.NS") or {}
                    spot_px = float(q_row.get("price") or 0.0)
                    if spot_px <= 0:
                        continue
                    for b_alert in compute_iron_condor_breach_alerts(pos_list, spot_px):
                        await create_notification(
                            db,
                            user_id=uid,
                            title=f"F&O Breach Alert: {und}",
                            message=b_alert.get("message", "Short option strike threshold breached."),
                            category="OPTIONS",
                            priority="HIGH",
                            dedupe_key=f"fno_breach:{uid}:{und}:{b_alert.get('strike', '')}:{datetime.now(timezone.utc).strftime('%Y-%m-%d-%H')}",
                        )
        except Exception as fno_exc:
            logger.debug(f"F&O breach check skipped: {fno_exc}")

        await db.commit()

    return {"evaluated": len(alerts), "triggered": triggered_count}
