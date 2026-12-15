"""
Paper trading service — virtual order simulation.
Phase 7 Advanced Simulation: Support for LIMIT/SL orders, Gap Risk, STT taxes, Intraday vs Delivery.
"""

from __future__ import annotations

import re
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.core.config import settings
from backend.core.logging_config import get_logger
from backend.core.audit_logger import log_security_event
from backend.core.event_bus import event_bus, OrderPlacedEvent, OrderExecutedEvent, OrderClosedEvent
from backend.core.market_hours import is_indian_market_open
from backend.core.telemetry import metrics
from backend.models.paper_trade import PaperTrade
from backend.services.market_data import market_data_service

logger = get_logger(__name__)

# Financial Risk & Circuit Breaker Thresholds
MAX_QUANTITY_PER_ORDER = 50_000
MAX_NOTIONAL_VALUE_PER_ORDER = 10_000_000.0  # ₹1 Crore max order notional value
MAX_PRICE_DEVIATION_PCT = 0.30              # Max ±30% deviation for LIMIT/SL from current market price


class PaperTradingService:
    """
    Simulates order execution with realistic slippage, commission, and taxes.
    Includes banking-grade financial risk controls and fat-finger circuit breakers.
    """

    @staticmethod
    async def place_order(
        db: AsyncSession,
        user_id: str,
        symbol: str,
        direction: str,
        quantity: int,
        order_type: str = "MARKET",
        product_type: str = "INTRADAY",
        limit_price: float | None = None,
        stop_price: float | None = None,
        target_price: float | None = None,
        stop_loss: float | None = None,
        target_1: float | None = None,
        target_2: float | None = None,
        target_3: float | None = None,
        trailing_enabled: bool = True,
        instrument_type: str = "EQUITY",
        underlying: str | None = None,
        expiry_date: date | str | None = None,
        strike_price: float | None = None,
        option_type: str | None = None,
        lot_size: int = 1,
        lots: int = 1,
        margin_blocked: float | None = None,
        basket_id: uuid.UUID | str | None = None,
        strategy_name: str | None = None,
        entry_price_override: float | None = None,
    ) -> PaperTrade:
        """Place a simulated equity or F&O order with strict financial validation (`U-169`)."""
        # 1. Direction, instrument type, and symbol sanitization
        if direction not in ("BUY", "SELL"):
            raise ValueError(f"Invalid direction '{direction}'. Must be BUY or SELL.")
        if not re.match(r"^[A-Za-z0-9.\-:&_]{1,64}$", symbol):
            raise ValueError(f"Invalid symbol format '{symbol}'. Potential malicious input.")

        inst_type = str(instrument_type or "EQUITY").upper().strip()
        if inst_type not in ("EQUITY", "OPT_CE", "OPT_PE", "FUT"):
            raise ValueError(f"Invalid instrument_type '{inst_type}'.")
        is_fno = inst_type != "EQUITY"

        parsed_exp: date | None = None
        if isinstance(expiry_date, date):
            parsed_exp = expiry_date
        elif isinstance(expiry_date, str) and expiry_date.strip():
            parsed_exp = date.fromisoformat(expiry_date.strip()[:10])

        eff_lot_size = max(1, int(lot_size or 1))
        eff_lots = max(1, int(lots or 1))
        if is_fno and eff_lot_size > 1 and quantity % eff_lot_size != 0:
            raise ValueError(
                f"F&O order quantity ({quantity}) for {symbol} must be an exact multiple of lot_size ({eff_lot_size})."
            )
        if is_fno and lot_size <= 1 and underlying:
            from backend.services.expiry_calendar import get_lot_size
            eff_lot_size = get_lot_size(underlying)
            eff_lots = max(1, quantity // max(1, eff_lot_size))

        # 2. Quantity boundaries (anti-overflow & sanity bounds)
        if quantity <= 0:
            raise ValueError("Quantity must be greater than 0.")
        if quantity > MAX_QUANTITY_PER_ORDER:
            raise ValueError(
                f"Quantity ({quantity:,}) exceeds the maximum allowable single-order risk limit of {MAX_QUANTITY_PER_ORDER:,} shares."
            )

        if order_type not in ("MARKET", "LIMIT", "SL", "SL_LIMIT"):
            raise ValueError(f"Invalid order type '{order_type}'.")

        # Normalize product_type aliases (CNC -> DELIVERY, MIS -> INTRADAY, NRML -> NRML for F&O)
        norm_product = product_type.upper().strip()
        if norm_product in ("CNC", "DELIVERY"):
            product_type = "DELIVERY"
        elif norm_product in ("MIS", "INTRADAY"):
            product_type = "INTRADAY"
        elif norm_product == "NRML" and is_fno:
            product_type = "NRML"
        else:
            raise ValueError(f"Invalid product type '{product_type}'. Must be INTRADAY (MIS), DELIVERY (CNC), or NRML (F&O).")

        # Enforce Short Selling logic: short sales in Indian equities must be INTRADAY
        if not is_fno and direction == "SELL" and product_type == "DELIVERY":
            product_type = "INTRADAY"

        if is_fno and underlying:
            try:
                from backend.data.ingestion.nse_scraper import nse_scraper
                from backend.services.expiry_calendar import normalize_fno_key
                ban_info = await nse_scraper.fetch_fno_ban_and_mwpl()
                ban_syms = {normalize_fno_key(x) for x in (ban_info.get("ban_symbols") or [])}
                if normalize_fno_key(underlying) in ban_syms:
                    raise ValueError(f"{underlying} is currently under NSE F&O Security Ban (MWPL >= 95%). Fresh orders blocked.")
            except ValueError:
                raise
            except Exception:
                pass

        # Fetch price (option chain lookup for OPT_CE/OPT_PE or primary quote feed)
        raw_price: float = 0.0
        if entry_price_override and float(entry_price_override) > 0:
            raw_price = float(entry_price_override)
        elif inst_type in ("OPT_CE", "OPT_PE") and underlying and strike_price:
            quote = await PaperTradingService._fetch_option_contract_quote(
                underlying=underlying,
                strike_price=float(strike_price),
                option_type="CE" if inst_type == "OPT_CE" else "PE",
                expiry_date=parsed_exp,
            )
            if quote and quote.get("price", 0) > 0:
                raw_price = float(quote["price"])
        if raw_price <= 0:
            quote = await market_data_service.fetch_quote(symbol if not (is_fno and underlying) else (underlying or symbol))
            if quote and quote.get("price"):
                raw_price = float(quote["price"])
        if raw_price <= 0:
            raise ValueError(f"Cannot fetch price for {symbol}. Market may be closed.")

        # 3. Notional risk limit (anti-leverage / capital overflow protection)
        notional_value = raw_price * quantity
        if notional_value > MAX_NOTIONAL_VALUE_PER_ORDER:
            log_security_event(
                event_type="ORDER_RISK_LIMIT_EXCEEDED",
                severity="WARNING",
                user_id=str(user_id),
                details={"symbol": symbol, "quantity": quantity, "notional_value": notional_value},
            )
            raise ValueError(
                f"Order notional value (₹{notional_value:,.2f}) exceeds the maximum allowable limit of ₹{MAX_NOTIONAL_VALUE_PER_ORDER:,.2f}."
            )

        if inst_type == "EQUITY" and quote and float(quote.get("volume") or 0) > 10000:
            est_day_vol = float(quote.get("volume") or 0)
            if quantity > est_day_vol * 0.02:
                logger.warning(
                    "Pre-trade liquidity participation warning: %s qty=%d exceeds 2%% of current volume (%.0f)",
                    symbol, quantity, est_day_vol,
                )

        # 4. Fat-Finger Price Deviation Bounds (validate before matching)
        if order_type in ("LIMIT", "GTT_OCO"):
            if limit_price is None:
                raise ValueError(f"Limit price must be provided for {order_type} orders.")
            deviation = abs(limit_price - raw_price) / raw_price
            if deviation > MAX_PRICE_DEVIATION_PCT:
                raise ValueError(
                    f"Limit price (₹{limit_price}) deviates by {deviation*100:.1f}% from market price (₹{raw_price}). "
                    f"Maximum allowed deviation is {int(MAX_PRICE_DEVIATION_PCT*100)}%. Fat-finger circuit breaker triggered."
                )

        if order_type == "BRACKET" and (stop_loss is None or (target_price is None and target_1 is None)):
            raise ValueError("BRACKET orders require both stop_loss and target_price/target_1.")
        if order_type == "TRAILING_SL":
            trailing_enabled = True

        if order_type in ("SL", "SL_LIMIT"):
            if stop_price is None:
                raise ValueError("Stop price must be provided for SL orders.")
            deviation = abs(stop_price - raw_price) / raw_price
            if deviation > MAX_PRICE_DEVIATION_PCT:
                raise ValueError(
                    f"Stop price (₹{stop_price}) deviates by {deviation*100:.1f}% from market price (₹{raw_price}). "
                    f"Maximum allowed deviation is {int(MAX_PRICE_DEVIATION_PCT*100)}%. Fat-finger circuit breaker triggered."
                )

        status = "PENDING"
        entry_price = None
        slippage_amount = 0.0

        # Order Book Liquidity Matching Engine ("Only sell when someone buys / Only buy when someone sells")
        from backend.services.market_depth_service import market_depth_service, MarketDepthService
        depth = None
        if inst_type == "EQUITY":
            try:
                depth = await market_depth_service.get_market_depth(symbol)
            except Exception:
                depth = None

        if order_type in ("MARKET", "BRACKET", "TRAILING_SL"):
            if depth:
                exec_price, slip, exec_status, reason = MarketDepthService.calculate_order_book_execution(
                    depth=depth,
                    direction=direction,
                    quantity=quantity,
                    order_type="MARKET",
                )
                if exec_status == "FILLED":
                    status = "OPEN"
                    entry_price = exec_price
                    slippage_amount = slip
                elif exec_status in ("PENDING_NO_BUYERS", "PENDING_NO_SELLERS"):
                    # Circuit breaker / exchange-closed lock: queue order cleanly as PENDING
                    status = "PENDING"
                    entry_price = None
                    slippage_amount = 0.0
                    logger.warning(f"Market order queued due to order book lock: {reason}")
                else:
                    raise ValueError(reason)
            else:
                status = "OPEN"
                slippage_amount = raw_price * settings.DEFAULT_SLIPPAGE_PCT
                entry_price = raw_price + slippage_amount if direction == "BUY" else raw_price - slippage_amount
        elif order_type == "LIMIT" and is_indian_market_open():
            # Immediately execute marketable LIMIT orders when live market liquidity satisfies the limit boundary
            if depth:
                exec_price, slip, exec_status, _ = MarketDepthService.calculate_order_book_execution(
                    depth=depth,
                    direction=direction,
                    quantity=quantity,
                    order_type="LIMIT",
                    limit_price=limit_price,
                )
                if exec_status == "FILLED":
                    status = "OPEN"
                    entry_price = exec_price
                    slippage_amount = slip
            else:
                is_marketable = (
                    (direction == "BUY" and raw_price <= float(limit_price))
                    or (direction == "SELL" and raw_price >= float(limit_price))
                )
                if is_marketable:
                    status = "OPEN"
                    slippage_amount = raw_price * settings.DEFAULT_SLIPPAGE_PCT
                    entry_price = raw_price + slippage_amount if direction == "BUY" else raw_price - slippage_amount

        # Normalize Progressive Coupled Ratchet targets when multi-tier T1/T2/T3 are supplied
        has_multi_targets = any(v is not None and float(v) > 0 for v in (target_1, target_2, target_3))
        eff_t1 = float(target_1) if (target_1 and float(target_1) > 0) else None
        eff_t2 = float(target_2) if (target_2 and float(target_2) > 0) else (float(target_price) if (has_multi_targets and target_price and float(target_price) > 0) else None)
        eff_t3 = float(target_3) if (target_3 and float(target_3) > 0) else None
        if has_multi_targets:
            candidates = [v for v in (eff_t1, eff_t2, eff_t3, target_price) if v is not None and float(v) > 0]
            eff_target_price = max(candidates) if direction == "BUY" else min(candidates)
        else:
            eff_target_price = target_price

        notional_val = float(entry_price or raw_price or 0.0) * max(1, int(quantity))
        if product_type == "DELIVERY":
            eff_commission = round(min(float(settings.DEFAULT_COMMISSION), max(0.05, notional_val * 0.0005)), 2)
        else:
            eff_commission = round(min(float(settings.DEFAULT_COMMISSION), max(0.10, notional_val * 0.001)), 2)
        if is_fno:
            from backend.services.options_engine import OptionsChainGenerator
            ch = OptionsChainGenerator.calculate_fno_statutory_charges(
                [{"action": direction, "type": (option_type or "XX"), "strike": float(strike_price or 0.0), "price": float(entry_price or raw_price), "lots": eff_lots, "lot_size": eff_lot_size}],
                lot_size=eff_lot_size,
                lots=eff_lots,
                instrument_type="FUT" if inst_type == "FUT" else "OPT",
            )
            eff_commission = float(ch.get("total_inr") or eff_commission)
            if margin_blocked is None:
                eff_margin = round(float(entry_price or raw_price) * quantity * (0.20 if inst_type == "FUT" else (1.0 if direction == "BUY" else 3.5)), 2)
            else:
                eff_margin = round(float(margin_blocked), 2)
        else:
            eff_margin = None

        parsed_basket_uuid = uuid.UUID(str(basket_id)) if basket_id else None

        trade = PaperTrade(
            user_id=uuid.UUID(str(user_id)),
            symbol=symbol,
            direction=direction,
            order_type=order_type,
            product_type=product_type,
            quantity=quantity,
            limit_price=Decimal(str(limit_price)) if limit_price else None,
            stop_price=Decimal(str(stop_price)) if stop_price else None,
            target_price=Decimal(str(round(eff_target_price, 4))) if eff_target_price else None,
            stop_loss=Decimal(str(stop_loss)) if stop_loss else None,
            target_1=Decimal(str(round(eff_t1, 4))) if eff_t1 else None,
            target_2=Decimal(str(round(eff_t2, 4))) if eff_t2 else None,
            target_3=Decimal(str(round(eff_t3, 4))) if eff_t3 else None,
            initial_stop_loss=Decimal(str(stop_loss)) if stop_loss else None,
            ratchet_stage="INITIAL",
            trailing_enabled=bool(trailing_enabled),
            status=status,
            commission=Decimal(str(round(eff_commission, 2))),
            instrument_type=inst_type,
            underlying=underlying.upper() if underlying else None,
            expiry_date=parsed_exp,
            strike_price=Decimal(str(strike_price)) if strike_price is not None else None,
            option_type=(option_type.upper()[:4] if option_type else ("CE" if inst_type == "OPT_CE" else ("PE" if inst_type == "OPT_PE" else None))),
            lot_size=eff_lot_size,
            lots=eff_lots,
            margin_blocked=Decimal(str(eff_margin)) if eff_margin is not None else None,
            basket_id=parsed_basket_uuid,
            strategy_name=(str(strategy_name)[:80] if strategy_name else None),
        )

        if status == "OPEN" and entry_price is not None:
            entry_dec = Decimal(str(round(entry_price, 4)))
            trade.entry_price = entry_dec
            trade.highest_price_recorded = entry_dec
            trade.lowest_price_recorded = entry_dec
            trade.slippage = Decimal(str(round(slippage_amount, 4)))

        db.add(trade)
        await db.flush()
        await db.refresh(trade)

        if status == "OPEN" and direction == "BUY":
            await PaperTradingService._deactivate_buy_proximity_alerts(db, str(user_id), symbol)
        
        log_security_event(
            event_type="ORDER_PLACED",
            severity="INFO",
            user_id=str(user_id),
            details={
                "trade_id": str(trade.id),
                "symbol": symbol,
                "direction": direction,
                "quantity": quantity,
                "order_type": order_type,
                "status": status,
                "price": entry_price or raw_price,
            },
        )

        # Track telemetry & publish domain event asynchronously
        metrics.inc_order(direction, order_type, status)
        await event_bus.publish(
            OrderPlacedEvent(
                user_id=str(user_id),
                trade_id=str(trade.id),
                symbol=symbol,
                direction=direction,
                quantity=quantity,
                order_type=order_type,
                price=float(entry_price or raw_price),
            )
        )

        if status == "OPEN":
            await event_bus.publish(
                OrderExecutedEvent(
                    user_id=str(user_id),
                    trade_id=str(trade.id),
                    symbol=symbol,
                    direction=direction,
                    quantity=quantity,
                    execution_price=float(entry_price or raw_price),
                    slippage=float(slippage_amount),
                )
            )
            logger.info(f"Market/marketable trade opened: {direction} {quantity}x{symbol} @ {entry_price:.4f}")
        else:
            logger.info(f"Pending order placed: {direction} {quantity}x{symbol} Type={order_type}")
            
        return trade

    @staticmethod
    async def _fetch_option_contract_quote(
        *,
        underlying: str,
        strike_price: float,
        option_type: str,
        expiry_date: date | None = None,
    ) -> dict | None:
        """Resolve current option premium from live/cached option chain for realistic F&O order fill & MTM (`U-169`)."""
        try:
            from backend.services.options_chain_feeder import fetch_option_chain
            spot_q = await market_data_service.fetch_quote(underlying)
            spot = float((spot_q or {}).get("price") or 0.0)
            if spot <= 0:
                return None
            exp_iso = expiry_date.isoformat() if expiry_date else None
            chain_obj = await fetch_option_chain(underlying, spot, expiry_date=exp_iso)
            for row in (chain_obj or {}).get("chain") or []:
                if abs(float(row.get("strike") or 0.0) - float(strike_price)) < 0.5:
                    side = row.get(option_type.upper()) or {}
                    px = float(side.get("lastPrice") or 0.0)
                    if px > 0:
                        return {"price": px, "delta": side.get("delta"), "gamma": side.get("gamma"), "theta": side.get("theta"), "vega": side.get("vega")}
        except Exception:
            pass
        return None

    @staticmethod
    async def place_basket_order(
        db: AsyncSession,
        *,
        user_id: str,
        underlying: str,
        strategy_name: str,
        legs: list[dict[str, Any]],
        lots: int = 1,
        product_type: str = "NRML",
        expiry_date: date | str | None = None,
    ) -> dict[str, Any]:
        """Atomically execute a multi-leg Options/F&O strategy basket with hedged margin estimation (`U-169`)."""
        if not legs or len(legs) > 6:
            raise ValueError("Strategy basket must contain 1 to 6 legs.")

        from backend.services.expiry_calendar import compute_expiry_schedule, get_lot_size, normalize_fno_key
        from backend.services.options_engine import OptionsChainGenerator

        spot_q = await market_data_service.fetch_quote(underlying)
        spot = float((spot_q or {}).get("price") or 0.0)
        if spot <= 0:
            raise ValueError(f"Cannot resolve spot price for {underlying} basket execution.")

        lot_size = get_lot_size(underlying, spot_price=spot)
        sched = compute_expiry_schedule(underlying)
        exp_str = str(expiry_date)[:10] if expiry_date else str(sched["active_expiry"])
        exp_tag = datetime.fromisoformat(exp_str).strftime("%y%b").upper()
        norm_key = normalize_fno_key(underlying)
        basket_uuid = uuid.uuid4()

        margin_info = OptionsChainGenerator.estimate_fno_margin(legs, spot_price=spot, lot_size=lot_size, lots=lots)
        total_margin = float(margin_info.get("estimated_margin_inr") or 0.0)
        per_leg_margin = round(total_margin / max(1, len(legs)), 2)

        placed: list[PaperTrade] = []
        qty = max(1, lot_size * max(1, int(lots or 1)))
        for lg in legs:
            act = str(lg.get("action") or "BUY").upper()
            opt_t = str(lg.get("type") or "CE").upper()
            strike_v = float(lg.get("strike") or 0.0)
            leg_px = float(lg.get("price") or 0.0) or None
            contract_sym = f"{norm_key}{exp_tag}{int(strike_v) if strike_v.is_integer() else strike_v}{opt_t}"
            tr = await PaperTradingService.place_order(
                db=db,
                user_id=user_id,
                symbol=contract_sym,
                direction=act,
                quantity=qty,
                order_type="MARKET",
                product_type=product_type,
                trailing_enabled=False,
                instrument_type=f"OPT_{opt_t}" if opt_t in ("CE", "PE") else "FUT",
                underlying=underlying,
                expiry_date=exp_str,
                strike_price=strike_v,
                option_type=opt_t,
                lot_size=lot_size,
                lots=lots,
                margin_blocked=per_leg_margin,
                basket_id=basket_uuid,
                strategy_name=strategy_name,
                entry_price_override=leg_px,
            )
            placed.append(tr)

        return {
            "basket_id": str(basket_uuid),
            "strategy_name": strategy_name,
            "underlying": underlying,
            "expiry_date": exp_str,
            "lot_size": lot_size,
            "lots": lots,
            "margin": margin_info,
            "trades": [
                {
                    "trade_id": str(t.id),
                    "symbol": t.symbol,
                    "direction": t.direction,
                    "quantity": t.quantity,
                    "strike_price": float(t.strike_price) if t.strike_price is not None else None,
                    "option_type": t.option_type,
                    "entry_price": float(t.entry_price) if t.entry_price is not None else None,
                    "status": t.status,
                }
                for t in placed
            ],
        }

    @staticmethod
    async def close_trade(
        db: AsyncSession,
        trade_id: str,
        user_id: str,
    ) -> PaperTrade:
        """Manually close an open paper trade at current market price."""
        result = await db.execute(
            select(PaperTrade).where(
                PaperTrade.id == uuid.UUID(trade_id),
                PaperTrade.user_id == uuid.UUID(user_id),
            )
        )
        trade = result.scalar_one_or_none()
        if not trade:
            raise ValueError("Trade not found.")

        if trade.status == "PENDING":
            trade.status = "CANCELLED"
            trade.closed_at = datetime.now(timezone.utc)
            await db.flush()
            log_security_event(
                event_type="ORDER_CANCELLED",
                severity="INFO",
                user_id=str(user_id),
                details={"trade_id": str(trade.id), "symbol": trade.symbol},
            )
            return trade

    @staticmethod
    async def _fetch_option_contract_quote(
        *,
        underlying: str,
        strike_price: float,
        option_type: str,
        expiry_date: date | None = None,
    ) -> dict | None:
        """Resolve current option premium from live/cached option chain for realistic F&O order fill & MTM (`U-169`)."""
        try:
            from backend.services.options_chain_feeder import fetch_option_chain
            spot_q = await market_data_service.fetch_quote(underlying)
            spot = float((spot_q or {}).get("price") or 0.0)
            if spot <= 0:
                return None
            exp_iso = expiry_date.isoformat() if expiry_date else None
            chain_obj = await fetch_option_chain(underlying, spot, expiry_date=exp_iso)
            for row in (chain_obj or {}).get("chain") or []:
                if abs(float(row.get("strike") or 0.0) - float(strike_price)) < 0.5:
                    side = row.get(option_type.upper()) or {}
                    px = float(side.get("lastPrice") or 0.0)
                    if px > 0:
                        return {"price": px, "delta": side.get("delta"), "gamma": side.get("gamma"), "theta": side.get("theta"), "vega": side.get("vega")}
        except Exception:
            pass
        return None

    @staticmethod
    async def place_basket_order(
        db: AsyncSession,
        *,
        user_id: str,
        underlying: str,
        strategy_name: str,
        legs: list[dict[str, Any]],
        lots: int = 1,
        product_type: str = "NRML",
        expiry_date: date | str | None = None,
    ) -> dict[str, Any]:
        """Atomically execute a multi-leg Options/F&O strategy basket with hedged margin estimation (`U-169`)."""
        if not legs or len(legs) > 6:
            raise ValueError("Strategy basket must contain 1 to 6 legs.")

        from backend.services.expiry_calendar import compute_expiry_schedule, get_lot_size, normalize_fno_key
        from backend.services.options_engine import OptionsChainGenerator

        spot_q = await market_data_service.fetch_quote(underlying)
        spot = float((spot_q or {}).get("price") or 0.0)
        if spot <= 0:
            raise ValueError(f"Cannot resolve spot price for {underlying} basket execution.")

        lot_size = get_lot_size(underlying, spot_price=spot)
        sched = compute_expiry_schedule(underlying)
        exp_str = str(expiry_date)[:10] if expiry_date else str(sched["active_expiry"])
        exp_tag = datetime.fromisoformat(exp_str).strftime("%y%b").upper()
        norm_key = normalize_fno_key(underlying)
        basket_uuid = uuid.uuid4()

        margin_info = OptionsChainGenerator.estimate_fno_margin(legs, spot_price=spot, lot_size=lot_size, lots=lots)
        total_margin = float(margin_info.get("estimated_margin_inr") or 0.0)
        per_leg_margin = round(total_margin / max(1, len(legs)), 2)

        placed: list[PaperTrade] = []
        qty = max(1, lot_size * max(1, int(lots or 1)))
        for lg in legs:
            act = str(lg.get("action") or "BUY").upper()
            opt_t = str(lg.get("type") or "CE").upper()
            strike_v = float(lg.get("strike") or 0.0)
            leg_px = float(lg.get("price") or 0.0) or None
            contract_sym = f"{norm_key}{exp_tag}{int(strike_v) if strike_v.is_integer() else strike_v}{opt_t}"
            tr = await PaperTradingService.place_order(
                db=db,
                user_id=user_id,
                symbol=contract_sym,
                direction=act,
                quantity=qty,
                order_type="MARKET",
                product_type=product_type,
                trailing_enabled=False,
                instrument_type=f"OPT_{opt_t}" if opt_t in ("CE", "PE") else "FUT",
                underlying=underlying,
                expiry_date=exp_str,
                strike_price=strike_v,
                option_type=opt_t,
                lot_size=lot_size,
                lots=lots,
                margin_blocked=per_leg_margin,
                basket_id=basket_uuid,
                strategy_name=strategy_name,
                entry_price_override=leg_px,
            )
            placed.append(tr)

        return {
            "basket_id": str(basket_uuid),
            "strategy_name": strategy_name,
            "underlying": underlying,
            "expiry_date": exp_str,
            "lot_size": lot_size,
            "lots": lots,
            "margin": margin_info,
            "trades": [
                {
                    "trade_id": str(t.id),
                    "symbol": t.symbol,
                    "direction": t.direction,
                    "quantity": t.quantity,
                    "strike_price": float(t.strike_price) if t.strike_price is not None else None,
                    "option_type": t.option_type,
                    "entry_price": float(t.entry_price) if t.entry_price is not None else None,
                    "status": t.status,
                }
                for t in placed
            ],
        }

        if trade.status != "OPEN":
            raise ValueError("Trade is already closed or cancelled.")

        inst_type = str(getattr(trade, "instrument_type", "EQUITY") or "EQUITY").upper()
        quote = None
        if inst_type in ("OPT_CE", "OPT_PE") and getattr(trade, "underlying", None) and getattr(trade, "strike_price", None):
            quote = await PaperTradingService._fetch_option_contract_quote(
                underlying=trade.underlying,
                strike_price=float(trade.strike_price),
                option_type=getattr(trade, "option_type", None) or ("CE" if inst_type == "OPT_CE" else "PE"),
                expiry_date=getattr(trade, "expiry_date", None),
            )
        if not quote or not quote.get("price"):
            quote = await market_data_service.fetch_quote(trade.symbol)
        if not quote or not quote.get("price"):
            raise ValueError(f"Cannot fetch exit price for {trade.symbol}.")

        raw_exit = quote["price"]
        await PaperTradingService._execute_exit(trade, raw_exit)
        await db.flush()
        
        log_security_event(
            event_type="ORDER_CLOSED",
            severity="INFO",
            user_id=str(user_id),
            details={
                "trade_id": str(trade.id),
                "symbol": trade.symbol,
                "exit_price": float(trade.exit_price),
                "realized_pnl": float(trade.realized_pnl),
            },
        )
        # Publish domain event for trade closure
        await event_bus.publish(
            OrderClosedEvent(
                user_id=str(user_id),
                trade_id=str(trade.id),
                symbol=trade.symbol,
                exit_price=float(trade.exit_price),
                realized_pnl=float(trade.realized_pnl),
            )
        )
        logger.info(f"Paper trade closed manually: {trade.symbol} PnL={trade.realized_pnl}")
        return trade

    @staticmethod
    async def _fetch_option_contract_quote(
        *,
        underlying: str,
        strike_price: float,
        option_type: str,
        expiry_date: date | None = None,
    ) -> dict | None:
        """Resolve current option premium from live/cached option chain for realistic F&O order fill & MTM (`U-169`)."""
        try:
            from backend.services.options_chain_feeder import fetch_option_chain
            spot_q = await market_data_service.fetch_quote(underlying)
            spot = float((spot_q or {}).get("price") or 0.0)
            if spot <= 0:
                return None
            exp_iso = expiry_date.isoformat() if expiry_date else None
            chain_obj = await fetch_option_chain(underlying, spot, expiry_date=exp_iso)
            for row in (chain_obj or {}).get("chain") or []:
                if abs(float(row.get("strike") or 0.0) - float(strike_price)) < 0.5:
                    side = row.get(option_type.upper()) or {}
                    px = float(side.get("lastPrice") or 0.0)
                    if px > 0:
                        return {"price": px, "delta": side.get("delta"), "gamma": side.get("gamma"), "theta": side.get("theta"), "vega": side.get("vega")}
        except Exception:
            pass
        return None

    @staticmethod
    async def place_basket_order(
        db: AsyncSession,
        *,
        user_id: str,
        underlying: str,
        strategy_name: str,
        legs: list[dict[str, Any]],
        lots: int = 1,
        product_type: str = "NRML",
        expiry_date: date | str | None = None,
    ) -> dict[str, Any]:
        """Atomically execute a multi-leg Options/F&O strategy basket with hedged margin estimation (`U-169`)."""
        if not legs or len(legs) > 6:
            raise ValueError("Strategy basket must contain 1 to 6 legs.")

        from backend.services.expiry_calendar import compute_expiry_schedule, get_lot_size, normalize_fno_key
        from backend.services.options_engine import OptionsChainGenerator

        spot_q = await market_data_service.fetch_quote(underlying)
        spot = float((spot_q or {}).get("price") or 0.0)
        if spot <= 0:
            raise ValueError(f"Cannot resolve spot price for {underlying} basket execution.")

        lot_size = get_lot_size(underlying, spot_price=spot)
        sched = compute_expiry_schedule(underlying)
        exp_str = str(expiry_date)[:10] if expiry_date else str(sched["active_expiry"])
        exp_tag = datetime.fromisoformat(exp_str).strftime("%y%b").upper()
        norm_key = normalize_fno_key(underlying)
        basket_uuid = uuid.uuid4()

        margin_info = OptionsChainGenerator.estimate_fno_margin(legs, spot_price=spot, lot_size=lot_size, lots=lots)
        total_margin = float(margin_info.get("estimated_margin_inr") or 0.0)
        per_leg_margin = round(total_margin / max(1, len(legs)), 2)

        placed: list[PaperTrade] = []
        qty = max(1, lot_size * max(1, int(lots or 1)))
        for lg in legs:
            act = str(lg.get("action") or "BUY").upper()
            opt_t = str(lg.get("type") or "CE").upper()
            strike_v = float(lg.get("strike") or 0.0)
            leg_px = float(lg.get("price") or 0.0) or None
            contract_sym = f"{norm_key}{exp_tag}{int(strike_v) if strike_v.is_integer() else strike_v}{opt_t}"
            tr = await PaperTradingService.place_order(
                db=db,
                user_id=user_id,
                symbol=contract_sym,
                direction=act,
                quantity=qty,
                order_type="MARKET",
                product_type=product_type,
                trailing_enabled=False,
                instrument_type=f"OPT_{opt_t}" if opt_t in ("CE", "PE") else "FUT",
                underlying=underlying,
                expiry_date=exp_str,
                strike_price=strike_v,
                option_type=opt_t,
                lot_size=lot_size,
                lots=lots,
                margin_blocked=per_leg_margin,
                basket_id=basket_uuid,
                strategy_name=strategy_name,
                entry_price_override=leg_px,
            )
            placed.append(tr)

        return {
            "basket_id": str(basket_uuid),
            "strategy_name": strategy_name,
            "underlying": underlying,
            "expiry_date": exp_str,
            "lot_size": lot_size,
            "lots": lots,
            "margin": margin_info,
            "trades": [
                {
                    "trade_id": str(t.id),
                    "symbol": t.symbol,
                    "direction": t.direction,
                    "quantity": t.quantity,
                    "strike_price": float(t.strike_price) if t.strike_price is not None else None,
                    "option_type": t.option_type,
                    "entry_price": float(t.entry_price) if t.entry_price is not None else None,
                    "status": t.status,
                }
                for t in placed
            ],
        }

    @staticmethod
    async def _execute_exit(
        trade: PaperTrade,
        exit_price_raw: float,
        *,
        enforce_divergence_guard: bool = False,
        trigger_level: float | None = None,
        reason_code: str | None = None,
    ) -> bool:
        """
        Internal helper to calculate slippage, taxes, and final PnL on exit matching against order book.
        When enforce_divergence_guard=True (automated exits), aborts safely if L2 order book or verified
        quote contradicts the trigger quote by > 1.5% or invalidates a TARGET_* auto-sell threshold.
        """
        from backend.services.market_depth_service import market_depth_service, MarketDepthService

        exit_direction = "SELL" if trade.direction == "BUY" else "BUY"
        exit_price = None
        depth_used = False
        inst_type = str(getattr(trade, "instrument_type", "EQUITY") or "EQUITY").upper()

        if inst_type == "EQUITY":
            try:
                depth = await market_depth_service.get_market_depth(trade.symbol)
                if depth:
                    exec_p, _, exec_status, _ = MarketDepthService.calculate_order_book_execution(
                        depth=depth,
                        direction=exit_direction,
                        quantity=trade.quantity,
                        order_type="MARKET",
                    )
                    if exec_status == "FILLED" and exec_p > 0:
                        exit_price = float(exec_p)
                        depth_used = True
            except Exception:
                pass

        if enforce_divergence_guard and depth_used and exit_price is not None and exit_price_raw > 0:
            div_pct = abs(exit_price - exit_price_raw) / exit_price_raw
            is_buy = str(trade.direction).upper() == "BUY"
            is_target_reason = bool(reason_code and reason_code.startswith("SYSTEM_AUTO_TARGET"))
            violates_target = False
            if is_target_reason and trigger_level and trigger_level > 0:
                violates_target = (
                    (exit_price < trigger_level * 0.99) if is_buy else (exit_price > trigger_level * 1.01)
                )

            if div_pct > 0.015 or violates_target:
                # Clear potentially stale cached quote and re-check primary quote feed before confirming
                try:
                    from backend.core.cache import cache_delete
                    await cache_delete(f"quote:{trade.symbol}")
                except Exception:
                    pass
                verified_price = None
                try:
                    fresh_q = await market_data_service.fetch_quote(trade.symbol)
                    if fresh_q and float(fresh_q.get("price") or 0.0) > 0:
                        verified_price = float(fresh_q["price"])
                except Exception:
                    verified_price = None

                still_contradicted = True
                if verified_price is not None:
                    verified_div = abs(verified_price - exit_price_raw) / exit_price_raw
                    verified_ok_target = True
                    if is_target_reason and trigger_level and trigger_level > 0:
                        verified_ok_target = (
                            (verified_price >= trigger_level * 0.99) if is_buy else (verified_price <= trigger_level * 1.01)
                        )
                    if verified_div <= 0.015 and verified_ok_target:
                        # Fresh quote confirms trigger was genuine; trust verified live price over stale depth
                        exit_price = verified_price
                        still_contradicted = False

                if still_contradicted:
                    logger.warning(
                        f"Blocked anomalous auto-exit for {trade.symbol} ({reason_code or 'AUTO'}): "
                        f"trigger=₹{exit_price_raw:.2f}, depth_exec=₹{exit_price:.2f}, "
                        f"verified_quote={verified_price}, target={trigger_level}"
                    )
                    return False

        if exit_price is None:
            slippage = exit_price_raw * settings.DEFAULT_SLIPPAGE_PCT
            exit_price = exit_price_raw - slippage if trade.direction == "BUY" else exit_price_raw + slippage

        multiplier = 1 if trade.direction == "BUY" else -1

        # Calculate STT / statutory exit taxes
        stt_tax = 0.0
        if inst_type == "EQUITY":
            if trade.product_type == "DELIVERY":
                stt_tax = exit_price * trade.quantity * 0.001
        else:
            from backend.services.options_engine import OptionsChainGenerator
            ch_ex = OptionsChainGenerator.calculate_fno_statutory_charges(
                [{"action": exit_direction, "type": getattr(trade, "option_type", "XX") or "XX", "strike": float(getattr(trade, "strike_price", 0) or 0), "price": float(exit_price), "lots": int(getattr(trade, "lots", 1) or 1), "lot_size": int(getattr(trade, "lot_size", 1) or 1)}],
                lot_size=int(getattr(trade, "lot_size", 1) or 1),
                lots=int(getattr(trade, "lots", 1) or 1),
                instrument_type="FUT" if inst_type == "FUT" else "OPT",
            )
            stt_tax = float(ch_ex.get("total_inr") or 0.0)

        realized_pnl = multiplier * (exit_price - float(trade.entry_price)) * trade.quantity - float(trade.commission) - stt_tax

        trade.exit_price = Decimal(str(round(exit_price, 4)))
        trade.stt_tax = Decimal(str(round(stt_tax, 2)))
        trade.realized_pnl = Decimal(str(round(realized_pnl, 4)))
        trade.status = "CLOSED"
        trade.closed_at = datetime.now(timezone.utc)
        return True

    @staticmethod
    async def evaluate_pending_orders(db: AsyncSession, user_id: str | None = None) -> int:
        """Check all PENDING orders (MARKET AMO, LIMIT, SL, SL_LIMIT) and execute against live liquidity."""
        from backend.services.market_depth_service import market_depth_service, MarketDepthService

        stmt = select(PaperTrade).where(PaperTrade.status == "PENDING")
        if user_id:
            stmt = stmt.where(PaperTrade.user_id == uuid.UUID(str(user_id)))
        result = await db.execute(stmt)
        pending_orders = result.scalars().all()
        if not pending_orders:
            return 0

        pending_symbols = list({o.symbol for o in pending_orders})
        quotes_map = await market_data_service.fetch_quotes_bulk(pending_symbols) if pending_symbols else {}

        executed_count = 0
        for order in pending_orders:
            quote = quotes_map.get(order.symbol)
            if not quote or not quote.get("price"):
                quote = await market_data_service.fetch_quote(order.symbol)
            if not quote or not quote.get("price"):
                continue

            current_price = float(quote["price"])
            triggered = False

            if order.order_type == "MARKET":
                # After-Market / Liquidity-Locked MARKET orders execute as soon as market depth unlocks
                triggered = True
            elif order.order_type == "LIMIT" and order.limit_price is not None:
                lim = float(order.limit_price)
                if order.direction == "BUY" and current_price <= lim:
                    triggered = True
                elif order.direction == "SELL" and current_price >= lim:
                    triggered = True
            elif order.order_type == "SL" and order.stop_price is not None:
                stp = float(order.stop_price)
                if order.direction == "BUY" and current_price >= stp:
                    triggered = True
                elif order.direction == "SELL" and current_price <= stp:
                    triggered = True
            elif order.order_type == "SL_LIMIT" and order.stop_price is not None:
                stp = float(order.stop_price)
                lim = float(order.limit_price) if order.limit_price is not None else None
                if order.direction == "BUY" and current_price >= stp and (lim is None or current_price <= lim):
                    triggered = True
                elif order.direction == "SELL" and current_price <= stp and (lim is None or current_price >= lim):
                    triggered = True

            if not triggered:
                continue

            try:
                depth = await market_depth_service.get_market_depth(order.symbol)
                exec_p, slip_amt, exec_stat, _ = MarketDepthService.calculate_order_book_execution(
                    depth=depth,
                    direction=order.direction,
                    quantity=order.quantity,
                    order_type="MARKET",
                )
                if exec_stat == "FILLED":
                    entry_price = exec_p
                    slippage_amount = slip_amt
                else:
                    continue  # Wait for liquidity / session unlock
            except Exception:
                slippage_amount = current_price * settings.DEFAULT_SLIPPAGE_PCT
                entry_price = current_price + slippage_amount if order.direction == "BUY" else current_price - slippage_amount

            entry_dec = Decimal(str(round(entry_price, 4)))
            order.entry_price = entry_dec
            order.highest_price_recorded = entry_dec
            order.lowest_price_recorded = entry_dec
            if order.stop_loss is not None and order.initial_stop_loss is None:
                order.initial_stop_loss = order.stop_loss
            order.slippage = Decimal(str(round(slippage_amount, 4)))
            order.status = "OPEN"
            order.opened_at = datetime.now(timezone.utc)
            executed_count += 1

            if str(order.direction).upper() == "BUY":
                await PaperTradingService._deactivate_buy_proximity_alerts(db, str(order.user_id), order.symbol)

            try:
                from backend.services.notification_service import notify_order_filled
                await notify_order_filled(db, order)
            except Exception:
                pass

            await event_bus.publish(
                OrderExecutedEvent(
                    user_id=str(order.user_id),
                    trade_id=str(order.id),
                    symbol=order.symbol,
                    direction=order.direction,
                    quantity=order.quantity,
                    execution_price=float(order.entry_price),
                    slippage=float(order.slippage),
                )
            )
            logger.info(
                f"Auto-executed pending {order.order_type} order: {order.direction} {order.quantity}x{order.symbol} @ {entry_price:.4f}"
            )

        return executed_count

    @staticmethod
    def _step_ratchet_sl(
        *,
        direction: str,
        product_type: str,
        entry_p: float,
        current_price: float,
        best_p: float,
        curr_sl: float | None,
        initial_sl: float | None,
        t1_val: float,
        t2_val: float,
        t3_val: float,
        has_t2: bool,
        has_t3: bool,
        prev_stage: str,
        atr_trail_pct: float,
    ) -> tuple[float, str, bool]:
        """
        Compute updated trailing Stop-Loss and ratchet stage symmetrically for BUY and SELL.

        Uses Two-Step Risk Reduction (-0.35R @ T1 -> BE+0.2% @ 1.5R -> +1.0R @ 2.0R) for
        INTRADAY or tight-R trades so normal intraday swings are not choked out or stopped
        immediately by a hardcoded +/-1% offset, while preserving +/-1% BE lock on wider
        DELIVERY swing trades.
        """
        is_buy = direction == "BUY"
        sign = 1.0 if is_buy else -1.0

        def reached(level: float) -> bool:
            return best_p >= level if is_buy else best_p <= level

        def advance_guard(existing: float, candidate: float) -> float:
            """Advance SL in profit direction without pushing a newly raised stop past current_price."""
            is_better = (candidate > existing) if is_buy else (candidate < existing)
            if not is_better:
                return existing
            if is_buy and candidate >= current_price and existing < current_price:
                safe_cap = round(current_price * 0.9985, 2)
                return max(existing, safe_cap)
            if (not is_buy) and candidate <= current_price and existing > current_price:
                safe_cap = round(current_price * 1.0015, 2)
                return min(existing, safe_cap)
            return round(candidate, 2)

        default_sl = round(entry_p * (0.96 if is_buy else 1.04), 2)
        sl_bound = curr_sl if curr_sl is not None else default_sl
        init_sl = initial_sl if initial_sl is not None else sl_bound
        init_risk = abs(entry_p - init_sl)
        new_stage = prev_stage

        # Detect tight-R / intraday geometry where +1% exceeds initial risk / T1
        is_tight_r = (product_type == "INTRADAY") or (
            t1_val > 0 and ((t1_val < entry_p * 1.01) if is_buy else (t1_val > entry_p * 0.99))
        )

        if has_t2 and t1_val > 0 and reached(t1_val):
            half_t2 = t1_val + 0.5 * (t2_val - t1_val)
            if is_tight_r and init_risk > 0:
                # Stage 1A (1.0R): Cut stop-loss risk by 65% to Entry -/+ 0.35R
                risk_cut_sl = entry_p - sign * (0.35 * init_risk)
                sl_bound = advance_guard(sl_bound, risk_cut_sl)
                if new_stage == "INITIAL":
                    new_stage = "RISK_REDUCED"

                # Stage 1B (1.5R): Move SL to Breakeven + 0.2% brokerage cushion
                be_trigger = min(half_t2, entry_p + 1.5 * init_risk) if is_buy else max(half_t2, entry_p - 1.5 * init_risk)
                if reached(be_trigger):
                    be_lock = entry_p * (1.002 if is_buy else 0.998)
                    sl_bound = advance_guard(sl_bound, be_lock)
                    if new_stage in ("INITIAL", "RISK_REDUCED"):
                        new_stage = "BREAKEVEN_LOCKED"

                # Stage 2 (~1.95R, strictly before T2 even with fill slippage): Lock full Target 1 (+1.0R)
                t1_lock_trigger = (
                    min(t1_val + 0.8 * (t2_val - t1_val), max(half_t2, entry_p + 2.0 * init_risk))
                    if is_buy
                    else max(t1_val - 0.8 * (t1_val - t2_val), min(half_t2, entry_p - 2.0 * init_risk))
                )
            else:
                # Classic wider DELIVERY swing: lock Entry +/- 0.3% (breakeven + charges) once T1 is crossed
                be_lock = entry_p * (1.003 if is_buy else 0.997)
                sl_bound = advance_guard(sl_bound, be_lock)
                if new_stage == "INITIAL":
                    new_stage = "BREAKEVEN_LOCKED"
                t1_lock_trigger = half_t2

            if reached(t1_lock_trigger):
                sl_bound = advance_guard(sl_bound, t1_val)
                if new_stage in ("INITIAL", "RISK_REDUCED", "BREAKEVEN_LOCKED"):
                    new_stage = "T2_RATCHET_ACTIVE"

        # Stage 3: T2 crossed while hunting T3 runner -> lock T1/trail peak with breathing room
        if has_t3 and reached(t2_val):
            trail_pct = max(atr_trail_pct, 0.025 if product_type == "DELIVERY" else 0.012)
            t2_anchor = max(t1_val, best_p * (1.0 - trail_pct)) if is_buy else min(t1_val, best_p * (1.0 + trail_pct))
            sl_bound = advance_guard(sl_bound, t2_anchor)

            peak_trail = round(best_p * (1.0 - trail_pct if is_buy else 1.0 + trail_pct), 2)
            if (is_buy and peak_trail > sl_bound and peak_trail < current_price) or (
                (not is_buy) and peak_trail < sl_bound and peak_trail > current_price
            ):
                sl_bound = peak_trail
            new_stage = "T3_RATCHET_ACTIVE"

        changed = (sl_bound > (curr_sl or 0.0)) if is_buy else (sl_bound < (curr_sl or float("inf")))
        return round(sl_bound, 4), new_stage, changed

    @staticmethod
    async def evaluate_open_trades(db: AsyncSession):
        """
        Check all OPEN trades against targets, progressive T1 -> T2 -> T3 Coupled Ratchet trailing stops,
        and initial stop losses using a single batched market quote call per sweep.
        """
        result = await db.execute(select(PaperTrade).where(PaperTrade.status == "OPEN"))
        open_trades = result.scalars().all()
        if not open_trades:
            return

        # Read coupled ratchet toggle once per sweep (gracefully skips if mocked DB)
        coupled_ratchet_enabled = True
        atr_trail_pct = 0.015
        try:
            from unittest.mock import MagicMock, AsyncMock
            if not isinstance(db, (MagicMock, AsyncMock)) and hasattr(db, "get_bind"):
                bind = db.get_bind()
                if bind is not None and not isinstance(bind, (MagicMock, AsyncMock)):
                    from backend.models.settings import SystemSettings
                    cfg_rows = (
                        await db.execute(
                            select(SystemSettings).where(
                                SystemSettings.key.in_(["enable_coupled_ratchet", "swing_atr_multiplier"])
                            )
                        )
                    ).scalars().all()
                    for row in cfg_rows:
                        if row.key == "enable_coupled_ratchet" and row.value is not None:
                            coupled_ratchet_enabled = str(row.value).strip().lower() in ("true", "1", "yes", "on")
                        elif row.key == "swing_atr_multiplier" and row.value is not None:
                            atr_mult = max(0.5, min(float(row.value), 5.0))
                            atr_trail_pct = max(0.01, min(0.04, atr_mult * 0.01))
        except Exception:
            pass

        open_symbols = list({
            t.symbol for t in open_trades
            if t.target_price or t.stop_loss or getattr(t, "target_1", None) or getattr(t, "target_2", None) or getattr(t, "target_3", None)
        })
        if not open_symbols:
            return
        quotes_map = await market_data_service.fetch_quotes_bulk(open_symbols, use_fallback=True)

        for trade in open_trades:
            t1_dec = getattr(trade, "target_1", None)
            t2_dec = getattr(trade, "target_2", None)
            t3_dec = getattr(trade, "target_3", None)
            if not (trade.target_price or trade.stop_loss or t1_dec or t2_dec or t3_dec):
                continue

            clean_sym = trade.symbol.replace(".NS", "").replace(".BO", "").strip().upper()
            quote = (
                quotes_map.get(trade.symbol)
                or quotes_map.get(f"{clean_sym}.NS")
                or quotes_map.get(f"{clean_sym}.BO")
                or quotes_map.get(clean_sym)
            )
            if (not quote or not quote.get("price")) and len(open_symbols) <= 3:
                quote = await market_data_service.fetch_quote(trade.symbol)
            if not quote or not quote.get("price"):
                continue

            current_price = float(quote["price"])
            entry_p = float(trade.entry_price or current_price)
            prev_stage = str(getattr(trade, "ratchet_stage", "INITIAL") or "INITIAL")
            prev_init_sl_dec = getattr(trade, "initial_stop_loss", None)
            prev_sl_dec = getattr(trade, "stop_loss", None)
            has_multi = any(v is not None and float(v) > 0 for v in (t1_dec, t2_dec, t3_dec))
            trailing_on = bool(getattr(trade, "trailing_enabled", True)) and coupled_ratchet_enabled and has_multi

            triggered_exit = False
            new_stage = prev_stage
            curr_sl = float(prev_sl_dec) if prev_sl_dec is not None else None
            is_buy = trade.direction == "BUY"
            prev_ext_dec = getattr(trade, "highest_price_recorded" if is_buy else "lowest_price_recorded", None)
            trigger_level: float | None = None

            if trailing_on and entry_p > 0:
                if trade.initial_stop_loss is None and curr_sl is not None:
                    trade.initial_stop_loss = Decimal(str(round(curr_sl, 4)))
                init_sl_val = float(trade.initial_stop_loss) if trade.initial_stop_loss is not None else curr_sl
                prod_type = str(getattr(trade, "product_type", "DELIVERY") or "DELIVERY").upper()

                t1_val = float(t1_dec or trade.target_price or 0.0)
                t2_val = float(t2_dec or 0.0)
                t3_val = float(t3_dec or 0.0)
                has_t2 = bool(t2_val > t1_val > 0) if is_buy else bool(0 < t2_val < t1_val)
                has_t3 = bool(has_t2 and (t3_val > t2_val if is_buy else 0 < t3_val < t2_val))

                if is_buy:
                    prev_ext = float(prev_ext_dec or entry_p)
                    best_p = max(prev_ext, entry_p, current_price)
                    trade.highest_price_recorded = Decimal(str(round(best_p, 4)))
                    hit_t3 = has_t3 and current_price >= t3_val
                    hit_t2 = has_t2 and (not has_t3) and current_price >= t2_val
                    hit_t1 = (not has_t2) and t1_val > 0 and current_price >= t1_val
                else:
                    prev_ext = float(prev_ext_dec or entry_p)
                    best_p = min(prev_ext, entry_p, current_price)
                    trade.lowest_price_recorded = Decimal(str(round(best_p, 4)))
                    hit_t3 = has_t3 and current_price <= t3_val
                    hit_t2 = has_t2 and (not has_t3) and current_price <= t2_val
                    hit_t1 = (not has_t2) and t1_val > 0 and current_price <= t1_val

                # 1. Check ultimate progressive target exit first (T3 if present, else T2, else T1)
                if hit_t3:
                    new_stage = "TARGET_3_ACHIEVED"
                    triggered_exit = True
                    trigger_level = t3_val
                elif hit_t2:
                    new_stage = "TARGET_2_ACHIEVED"
                    triggered_exit = True
                    trigger_level = t2_val
                elif hit_t1:
                    new_stage = "TARGET_1_ACHIEVED"
                    triggered_exit = True
                    trigger_level = t1_val
                else:
                    # 2. Apply Progressive Ratchet SL Step-Ups (Two-Step Intraday vs Wide Delivery)
                    prev_stage_before_ratchet = new_stage
                    new_sl_val, new_stage, sl_changed = PaperTradingService._step_ratchet_sl(
                        direction=trade.direction,
                        product_type=prod_type,
                        entry_p=entry_p,
                        current_price=current_price,
                        best_p=best_p,
                        curr_sl=curr_sl,
                        initial_sl=init_sl_val,
                        t1_val=t1_val,
                        t2_val=t2_val,
                        t3_val=t3_val,
                        has_t2=has_t2,
                        has_t3=has_t3,
                        prev_stage=new_stage,
                        atr_trail_pct=atr_trail_pct,
                    )
                    if sl_changed:
                        trade.stop_loss = Decimal(str(new_sl_val))
                    curr_sl = float(trade.stop_loss) if trade.stop_loss is not None else new_sl_val

                    # Partial 50% booking @ 1.0R (`T1`) + Breakeven SL Shift for Auto-Trader (`U-131`) & 90m Stagnation Time-Stop (`U-123`)
                    strat_tag = str(getattr(trade, "strategy_name", "") or "").upper()
                    t1_hit_cond = (t1_val > 0 and ((current_price >= t1_val) if is_buy else (current_price <= t1_val)))
                    if (
                        strat_tag == "INTRADAY_50PCT_T1_BE"
                        and prod_type == "INTRADAY"
                        and trade.quantity >= 4
                        and t1_hit_cond
                        and prev_stage_before_ratchet in ("INITIAL", "RISK_REDUCED")
                    ):
                        half_qty = trade.quantity // 2
                        rem_qty = trade.quantity - half_qty
                        if half_qty >= 1 and rem_qty >= 1:
                            mult_sign = 1.0 if is_buy else -1.0
                            be_sl = round(entry_p * (1.0015 if is_buy else 0.9985), 4)
                            part_pnl = mult_sign * (current_price - entry_p) * half_qty - 10.0
                            closed_part = PaperTrade(
                                user_id=trade.user_id,
                                symbol=trade.symbol,
                                direction=trade.direction,
                                order_type="MARKET",
                                product_type=trade.product_type,
                                quantity=half_qty,
                                entry_price=trade.entry_price,
                                exit_price=Decimal(str(round(current_price, 4))),
                                commission=Decimal("10.00"),
                                stt_tax=Decimal("0.00"),
                                realized_pnl=Decimal(str(round(part_pnl, 4))),
                                status="CLOSED",
                                closed_by="AUTO_SYSTEM",
                                exit_reason="SYSTEM_AUTO_PARTIAL_T1_50PCT",
                                ratchet_stage="PARTIAL_50_T1_BOOKED",
                                strategy_name="INTRADAY_50PCT_BOOKED",
                                opened_at=trade.opened_at,
                                closed_at=datetime.now(timezone.utc),
                            )
                            db.add(closed_part)
                            trade.quantity = rem_qty
                            trade.commission = Decimal("10.00")
                            trade.stop_loss = Decimal(str(be_sl))
                            curr_sl = be_sl
                            new_stage = "BREAKEVEN_LOCKED"
                            trade.strategy_name = "INTRADAY_RUNNER_ACTIVE"
                    elif (
                        strat_tag in ("INTRADAY_50PCT_T1_BE", "INTRADAY_TIME_STOP")
                        and prod_type == "INTRADAY"
                        and init_sl_val is not None
                        and isinstance(trade.opened_at, datetime)
                    ):
                        opened_utc = trade.opened_at if trade.opened_at.tzinfo else trade.opened_at.replace(tzinfo=timezone.utc)
                        held_mins = (datetime.now(timezone.utc) - opened_utc).total_seconds() / 60.0
                        risk_dist = abs(entry_p - float(init_sl_val))
                        cur_r = (((current_price - entry_p) if is_buy else (entry_p - current_price)) / risk_dist) if risk_dist > 0 else 0.0
                        if held_mins >= 90.0 and -0.35 <= cur_r < 0.40:
                            # Stagnant 90m time-stop: exit flat/scratch to rotate slot cleanly (`U-123`)
                            new_stage = "TIME_STOP_STAGNANT"
                            triggered_exit = True
                            trigger_level = current_price

                    # Check stop-loss trigger on current tick
                    if not triggered_exit:
                        sl_hit = (current_price <= curr_sl) if is_buy else (current_price >= curr_sl)
                        if sl_hit:
                            in_profit = (curr_sl >= entry_p) if is_buy else (curr_sl <= entry_p)
                            if new_stage != "INITIAL" and in_profit:
                                new_stage = "STOPPED_IN_PROFIT"
                            else:
                                new_stage = "STOPLOSS_HIT"
                            triggered_exit = True
                            trigger_level = curr_sl

                trade.ratchet_stage = new_stage
            else:
                # Standard fixed single Target / Stop-Loss check
                fixed_exit_reason = None
                if trade.direction == "BUY":
                    if trade.target_price and current_price >= float(trade.target_price):
                        triggered_exit = True
                        fixed_exit_reason = "SYSTEM_AUTO_TARGET"
                        trigger_level = float(trade.target_price)
                    elif trade.stop_loss and current_price <= float(trade.stop_loss):
                        triggered_exit = True
                        fixed_exit_reason = "SYSTEM_AUTO_STOPLOSS"
                        trigger_level = float(trade.stop_loss)
                elif trade.direction == "SELL":
                    if trade.target_price and current_price <= float(trade.target_price):
                        triggered_exit = True
                        fixed_exit_reason = "SYSTEM_AUTO_TARGET"
                        trigger_level = float(trade.target_price)
                    elif trade.stop_loss and current_price >= float(trade.stop_loss):
                        triggered_exit = True
                        fixed_exit_reason = "SYSTEM_AUTO_STOPLOSS"
                        trigger_level = float(trade.stop_loss)

            if triggered_exit:
                if trailing_on:
                    stage_reason_map = {
                        "TARGET_3_ACHIEVED": "SYSTEM_AUTO_TARGET_3",
                        "TARGET_2_ACHIEVED": "SYSTEM_AUTO_TARGET_2",
                        "TARGET_1_ACHIEVED": "SYSTEM_AUTO_TARGET_1",
                        "STOPPED_IN_PROFIT": "SYSTEM_AUTO_STOP_IN_PROFIT",
                        "STOPLOSS_HIT": "SYSTEM_AUTO_STOPLOSS",
                        "TIME_STOP_STAGNANT": "SYSTEM_AUTO_TIME_STOP",
                    }
                    reason_code = stage_reason_map.get(new_stage, "SYSTEM_AUTO_TARGET")
                else:
                    reason_code = fixed_exit_reason or "SYSTEM_AUTO_TARGET"

                exit_ok = await PaperTradingService._execute_exit(
                    trade,
                    current_price,
                    enforce_divergence_guard=True,
                    trigger_level=trigger_level,
                    reason_code=reason_code,
                )
                if not exit_ok:
                    # Revert any tentative ratchet state mutation caused by a glitched outlier tick
                    trade.closed_by = None
                    trade.exit_reason = None
                    trade.ratchet_stage = prev_stage
                    trade.initial_stop_loss = prev_init_sl_dec
                    trade.stop_loss = prev_sl_dec
                    if is_buy:
                        trade.highest_price_recorded = prev_ext_dec
                    else:
                        trade.lowest_price_recorded = prev_ext_dec
                    continue

                trade.closed_by = "AUTO_SYSTEM"
                trade.exit_reason = reason_code
                if trailing_on and new_stage != prev_stage:
                    try:
                        from backend.api.websocket import broadcast_alert
                        await broadcast_alert(
                            {
                                "type": "COUPLED_RATCHET_UPDATE",
                                "symbol": trade.symbol,
                                "trade_id": str(trade.id),
                                "ratchet_stage": new_stage,
                                "new_stop_loss": float(trade.stop_loss) if trade.stop_loss is not None else None,
                                "current_price": current_price,
                                "message": f"{trade.symbol} progressed to {new_stage.replace('_', ' ')} (SL: ₹{float(trade.stop_loss or 0):,.2f})",
                            },
                            user_id=str(trade.user_id),
                        )
                    except Exception:
                        pass

                await PaperTradingService._deactivate_exit_alerts_if_flat(
                    db, str(trade.user_id), trade.symbol, active_open_trades=open_trades
                )
                try:
                    from backend.services.notification_service import notify_auto_sell_exit
                    exit_meta = PaperTradingService.resolve_trade_exit_details(trade)
                    exit_label = PaperTradingService.EXIT_REASON_LABELS.get(reason_code, "System Auto-Sell")
                    await notify_auto_sell_exit(db, trade, reason_code, exit_label, exit_meta)
                except Exception:
                    pass
                logger.info(f"Auto-exited trade ({trade.exit_reason} / {trade.ratchet_stage}): {trade.symbol} PnL={trade.realized_pnl}")
            elif trailing_on and new_stage != prev_stage:
                try:
                    from backend.api.websocket import broadcast_alert
                    await broadcast_alert(
                        {
                            "type": "COUPLED_RATCHET_UPDATE",
                            "symbol": trade.symbol,
                            "trade_id": str(trade.id),
                            "ratchet_stage": new_stage,
                            "new_stop_loss": float(trade.stop_loss) if trade.stop_loss is not None else None,
                            "current_price": current_price,
                            "message": f"{trade.symbol} progressed to {new_stage.replace('_', ' ')} (SL: ₹{float(trade.stop_loss or 0):,.2f})",
                        },
                        user_id=str(trade.user_id),
                    )
                except Exception:
                    pass

    EXIT_REASON_LABELS = {
        "SYSTEM_AUTO_TARGET": "System Auto-Sell (Target Hit)",
        "SYSTEM_AUTO_TARGET_1": "System Auto-Sell (Target 1 Achieved)",
        "SYSTEM_AUTO_TARGET_2": "System Auto-Sell (Target 2 Achieved)",
        "SYSTEM_AUTO_TARGET_3": "System Auto-Sell (Target 3 Achieved)",
        "SYSTEM_AUTO_STOP_IN_PROFIT": "System Auto-Sell (Trailing Profit Lock Hit)",
        "SYSTEM_AUTO_STOPLOSS": "System Auto-Sell (Stop-Loss Triggered)",
        "SYSTEM_AUTO_TIME_STOP": "System Auto-Sell (90m Intraday Time-Stop)",
        "SYSTEM_AUTO_PARTIAL_T1_50PCT": "Partial 50% Profit Booked @ 1.0R (SL @ Breakeven)",
        "SYSTEM_AUTO_EOD_INTRADAY": "System Auto-Sell (15:20 IST Intraday Square-Off)",
        "USER_MANUAL_EXIT": "User Manual Exit",
        "USER_CANCELLED": "User Cancelled Order",
    }

    @staticmethod
    def _canonical_symbol(sym: str | None) -> str:
        if not sym:
            return ""
        return str(sym).upper().strip().replace(".NS", "").replace(".BO", "")

    @staticmethod
    async def _deactivate_symbol_alerts_for_types(
        db: AsyncSession,
        user_id_str: str,
        symbol: str,
        condition_types: list[str],
    ) -> int:
        """Deactivate matching active Alert rows for a user + canonical symbol."""
        try:
            target_canon = PaperTradingService._canonical_symbol(symbol)
            if (
                not target_canon
                or db is None
                or not condition_types
                or type(db).__module__.startswith("unittest.mock")
            ):
                return 0
            uid = uuid.UUID(str(user_id_str))

            from backend.services.notification_service import session_has_table
            if not await session_has_table(db, "alerts"):
                return 0

            from backend.models.alert import Alert
            alert_res = await db.execute(
                select(Alert).where(
                    Alert.user_id == uid,
                    Alert.is_active == True,
                    Alert.condition_type.in_(condition_types),
                )
            )
            deactivated = 0
            for alert in alert_res.scalars().all():
                if not isinstance(alert, Alert):
                    continue
                if PaperTradingService._canonical_symbol(getattr(alert, "symbol", "")) == target_canon:
                    alert.is_active = False
                    deactivated += 1
            return deactivated
        except Exception as e:
            logger.debug(f"Skip alert cleanup for {symbol}: {e}")
            return 0

    @staticmethod
    async def _deactivate_buy_proximity_alerts(
        db: AsyncSession,
        user_id_str: str,
        symbol: str,
    ) -> int:
        """Deactivate pending BUY_PROXIMITY entry alerts once the BUY order fills."""
        return await PaperTradingService._deactivate_symbol_alerts_for_types(
            db, user_id_str, symbol, ["BUY_PROXIMITY"]
        )

    @staticmethod
    async def _deactivate_exit_alerts_if_flat(
        db: AsyncSession,
        user_id_str: str,
        symbol: str,
        active_open_trades: list[PaperTrade] | None = None,
    ) -> int:
        """
        When a user's final OPEN position for a symbol closes, deactivate lingering
        TARGET_*, STOP_LOSS_*, and BUY_PROXIMITY alerts for that symbol so exited
        positions do not continue firing false sell/risk alerts.
        """
        try:
            target_canon = PaperTradingService._canonical_symbol(symbol)
            if not target_canon or db is None:
                return 0
            uid = uuid.UUID(str(user_id_str))

            still_open = False
            if active_open_trades is not None:
                for ot in active_open_trades:
                    if (
                        getattr(ot, "status", None) == "OPEN"
                        and str(getattr(ot, "user_id", "")) == str(uid)
                        and PaperTradingService._canonical_symbol(getattr(ot, "symbol", "")) == target_canon
                    ):
                        still_open = True
                        break
            else:
                open_res = await db.execute(
                    select(PaperTrade).where(
                        PaperTrade.user_id == uid,
                        PaperTrade.status == "OPEN",
                    )
                )
                for ot in open_res.scalars().all():
                    if PaperTradingService._canonical_symbol(getattr(ot, "symbol", "")) == target_canon:
                        still_open = True
                        break

            if still_open:
                return 0

            return await PaperTradingService._deactivate_symbol_alerts_for_types(
                db,
                user_id_str,
                symbol,
                [
                    "TARGET_PROXIMITY",
                    "TARGET_HIT",
                    "STOP_LOSS_PROXIMITY",
                    "STOP_LOSS_HIT",
                    "BUY_PROXIMITY",
                ],
            )
        except Exception as e:
            logger.debug(f"Skip orphan alert cleanup for {symbol}: {e}")
            return 0

    @staticmethod
    def resolve_trade_exit_details(trade: PaperTrade, now_utc: datetime | None = None) -> dict:
        """
        Deterministically compute exit price, holding duration, charges, net %, and
        AUTO_SYSTEM vs USER_MANUAL attribution (including retroactive classification
        for legacy closed trades whose closed_by/exit_reason columns are NULL).
        """
        from datetime import timedelta
        now_ref = now_utc or datetime.now(timezone.utc)
        ist_tz = timezone(timedelta(hours=5, minutes=30))
        now_ist = now_ref.astimezone(ist_tz)

        opened_at_raw = getattr(trade, "opened_at", None)
        opened_at_utc = (
            opened_at_raw if isinstance(opened_at_raw, datetime) else now_ref
        )
        if opened_at_utc.tzinfo is None:
            opened_at_utc = opened_at_utc.replace(tzinfo=timezone.utc)

        closed_at_raw = getattr(trade, "closed_at", None)
        closed_at_utc = None
        if isinstance(closed_at_raw, datetime):
            closed_at_utc = closed_at_raw if closed_at_raw.tzinfo else closed_at_raw.replace(tzinfo=timezone.utc)

        status_str = str(getattr(trade, "status", "") or "").upper()
        end_ref = closed_at_utc if (status_str in ("CLOSED", "CANCELLED") and closed_at_utc) else now_ref
        delta_sec = max(0.0, (end_ref - opened_at_utc).total_seconds())
        days_held = int(delta_sec // 86400)
        rem_hours = int((delta_sec % 86400) // 3600)
        rem_mins = int((delta_sec % 3600) // 60)
        if days_held > 0:
            holding_duration_label = f"{days_held}d {rem_hours}h"
        elif rem_hours > 0:
            holding_duration_label = f"{rem_hours}h {rem_mins}m"
        else:
            holding_duration_label = f"{max(1, rem_mins)}m"

        opened_ist = opened_at_utc.astimezone(ist_tz)
        buy_date_formatted = opened_ist.strftime("%d %b %Y, %I:%M %p IST")
        is_bought_today = (opened_ist.date() == now_ist.date())

        sell_date_formatted = None
        is_sold_today = False
        if closed_at_utc:
            closed_ist = closed_at_utc.astimezone(ist_tz)
            sell_date_formatted = closed_ist.strftime("%d %b %Y, %I:%M %p IST")
            is_sold_today = (closed_ist.date() == now_ist.date())

        entry_p = float(trade.entry_price) if getattr(trade, "entry_price", None) is not None else None
        qty = int(getattr(trade, "quantity", 0) or 0)
        comm = float(trade.commission) if getattr(trade, "commission", None) is not None else 0.0
        stt = float(trade.stt_tax) if getattr(trade, "stt_tax", None) is not None else 0.0
        total_charges = round(comm + stt, 2)
        realized = float(trade.realized_pnl) if getattr(trade, "realized_pnl", None) is not None else None
        multiplier = 1 if str(getattr(trade, "direction", "BUY")).upper() == "BUY" else -1

        exit_p_raw = getattr(trade, "exit_price", None)
        exit_p = round(float(exit_p_raw), 2) if (exit_p_raw is not None and float(exit_p_raw) > 0) else None
        if exit_p is None and status_str == "CLOSED" and realized is not None and entry_p is not None and qty > 0:
            gross_derived = realized + comm + stt
            implied = entry_p + multiplier * (gross_derived / qty)
            if implied > 0:
                exit_p = round(implied, 2)

        gross_pnl = None
        pnl_pct = None
        if status_str == "CLOSED" and realized is not None:
            gross_pnl = round(realized + comm + stt, 2)
            invested = (entry_p * qty) if (entry_p and qty > 0) else 0.0
            if invested > 0:
                pnl_pct = round((realized / invested) * 100.0, 2)

        stored_closed_by = getattr(trade, "closed_by", None)
        stored_reason = getattr(trade, "exit_reason", None)
        ratchet_stage = str(getattr(trade, "ratchet_stage", "INITIAL") or "INITIAL")

        if isinstance(stored_closed_by, str) and stored_closed_by and isinstance(stored_reason, str) and stored_reason:
            closed_by = stored_closed_by
            exit_reason = stored_reason
        elif status_str == "CANCELLED":
            closed_by = "USER_MANUAL"
            exit_reason = "USER_CANCELLED"
        elif status_str == "CLOSED":
            stage_map = {
                "TARGET_3_ACHIEVED": ("AUTO_SYSTEM", "SYSTEM_AUTO_TARGET_3"),
                "TARGET_2_ACHIEVED": ("AUTO_SYSTEM", "SYSTEM_AUTO_TARGET_2"),
                "TARGET_1_ACHIEVED": ("AUTO_SYSTEM", "SYSTEM_AUTO_TARGET_1"),
                "STOPPED_IN_PROFIT": ("AUTO_SYSTEM", "SYSTEM_AUTO_STOP_IN_PROFIT"),
                "STOPLOSS_HIT": ("AUTO_SYSTEM", "SYSTEM_AUTO_STOPLOSS"),
            }
            if ratchet_stage in stage_map:
                closed_by, exit_reason = stage_map[ratchet_stage]
            else:
                tgt_candidates = [
                    float(v) for v in (
                        getattr(trade, "target_3", None),
                        getattr(trade, "target_2", None),
                        getattr(trade, "target_1", None),
                        getattr(trade, "target_price", None),
                    )
                    if v is not None and float(v) > 0
                ]
                primary_tgt = max(tgt_candidates) if (multiplier == 1 and tgt_candidates) else (min(tgt_candidates) if tgt_candidates else None)
                sl_val = float(trade.stop_loss) if getattr(trade, "stop_loss", None) is not None and float(trade.stop_loss) > 0 else None

                closed_by = "USER_MANUAL"
                exit_reason = "USER_MANUAL_EXIT"
                if exit_p is not None:
                    if multiplier == 1:
                        if primary_tgt is not None and exit_p >= primary_tgt * 0.999:
                            closed_by, exit_reason = "AUTO_SYSTEM", "SYSTEM_AUTO_TARGET"
                        elif sl_val is not None and exit_p <= sl_val * 1.001:
                            closed_by, exit_reason = "AUTO_SYSTEM", "SYSTEM_AUTO_STOPLOSS"
                    else:
                        if primary_tgt is not None and exit_p <= primary_tgt * 1.001:
                            closed_by, exit_reason = "AUTO_SYSTEM", "SYSTEM_AUTO_TARGET"
                        elif sl_val is not None and exit_p >= sl_val * 0.999:
                            closed_by, exit_reason = "AUTO_SYSTEM", "SYSTEM_AUTO_STOPLOSS"

                if closed_by == "USER_MANUAL" and str(getattr(trade, "product_type", "")).upper() == "INTRADAY" and closed_at_utc:
                    closed_ist = closed_at_utc.astimezone(ist_tz)
                    hm = closed_ist.hour * 60 + closed_ist.minute
                    if (15 * 60 + 18) <= hm <= (15 * 60 + 30):
                        closed_by, exit_reason = "AUTO_SYSTEM", "SYSTEM_AUTO_EOD_INTRADAY"
        else:
            closed_by = None
            exit_reason = None

        exit_reason_label = PaperTradingService.EXIT_REASON_LABELS.get(exit_reason) if exit_reason else None

        return {
            "exit_price": exit_p,
            "gross_pnl": gross_pnl,
            "total_charges": total_charges,
            "pnl_pct": pnl_pct,
            "days_held": days_held,
            "holding_duration_label": holding_duration_label,
            "buy_date_formatted": buy_date_formatted,
            "sell_date_formatted": sell_date_formatted,
            "is_bought_today": is_bought_today,
            "is_sold_today": is_sold_today,
            "closed_by": closed_by,
            "exit_reason": exit_reason,
            "exit_reason_label": exit_reason_label,
        }

    @staticmethod
    async def get_all_trades(db: AsyncSession, user_id: str) -> list[PaperTrade]:
        result = await db.execute(
            select(PaperTrade).where(
                PaperTrade.user_id == uuid.UUID(user_id),
            ).order_by(PaperTrade.opened_at.desc())
        )
        return result.scalars().all()


paper_trading_service = PaperTradingService()
