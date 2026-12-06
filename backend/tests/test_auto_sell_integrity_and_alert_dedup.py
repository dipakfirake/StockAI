"""
Regression tests covering:
1. Auto-sell depth/trigger divergence guard (blocks SAREGAMA-style Target 3 exit at ₹620.60 when target is ₹755).
2. Deactivation of BUY_PROXIMITY alerts when BUY orders fill & skipping BUY_PROXIMITY on open BUY holdings.
3. Upsert deduplication in /screener-setup, STOP_LOSS_PROXIMITY strict corridor, live LTP message formatting,
   and suppression of unconfirmed terminal TARGET_HIT/STOP_LOSS_HIT feed spikes.
4. FyersStreamService._on_tick outlier spike rejection (>22% vs prev_close or >12% instant jump).
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from backend.api.alerts import ScreenerAlertSetupRequest, setup_screener_coupled_alerts
from backend.models.alert import Alert
from backend.models.notification import Notification
from backend.models.paper_trade import PaperTrade
from backend.models.settings import SystemSettings
from backend.models.user import User
from backend.services.fyers_stream import FyersStreamService, _MEMORY_QUOTES, _MEMORY_QUOTE_TIMES
from backend.services.paper_trading import PaperTradingService
from backend.tasks.alert_tasks import _evaluate_alerts_async


@compiles(PG_UUID, "sqlite")
def _compile_pg_uuid_sqlite(type_, compiler, **kw):
    return "CHAR(36)"


class _AsyncSQLiteProxy:
    def __init__(self, s: Session):
        self._s = s

    def add(self, obj):
        return self._s.add(obj)

    def add_all(self, objs):
        return self._s.add_all(objs)

    async def execute(self, stmt, params=None, **kwargs):
        return self._s.execute(stmt, params or {}, **kwargs)

    async def flush(self):
        return self._s.flush()

    async def commit(self):
        return self._s.commit()

    async def rollback(self):
        return self._s.rollback()

    async def refresh(self, inst):
        return self._s.refresh(inst)


@contextmanager
def _sqlite_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    for tbl in (
        User.__table__,
        SystemSettings.__table__,
        PaperTrade.__table__,
        Alert.__table__,
        Notification.__table__,
    ):
        tbl.create(bind=engine, checkfirst=True)
    SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)
    s = SessionLocal()
    try:
        yield _AsyncSQLiteProxy(s), s
    finally:
        s.close()
        engine.dispose()


@pytest.mark.asyncio
async def test_auto_sell_blocks_depth_divergence_and_restores_trade_state():
    """
    If bulk quote spikes to T3 (>= ₹755) while L2 order book & fresh quote show ₹620.60,
    evaluate_open_trades must abort the erroneous Target-3 auto-sell, preserve OPEN status,
    revert any tentative peak/ratchet mutation, and emit no AUTO_SELL notification.
    """
    with _sqlite_db() as (db, sync_s):
        user = User(id=uuid.uuid4(), email="saregama@stockai.com", name="Tester", hashed_password="x", is_active=True)
        db.add(user)
        trade = PaperTrade(
            id=uuid.uuid4(),
            user_id=user.id,
            symbol="SAREGAMA.NS",
            direction="BUY",
            order_type="SL",
            product_type="DELIVERY",
            quantity=10,
            entry_price=Decimal("613.75"),
            stop_loss=Decimal("588.00"),
            initial_stop_loss=Decimal("588.00"),
            target_price=Decimal("715.38"),
            target_1=Decimal("667.00"),
            target_2=Decimal("715.38"),
            target_3=Decimal("755.00"),
            highest_price_recorded=Decimal("622.50"),
            lowest_price_recorded=Decimal("613.75"),
            ratchet_stage="INITIAL",
            trailing_enabled=True,
            status="OPEN",
            commission=Decimal("20.00"),
        )
        db.add(trade)
        await db.commit()

        real_depth = {
            "ltp": 620.60,
            "total_buy_qty": 1000,
            "total_sell_qty": 1000,
            "bids": [{"price": 620.60, "quantity": 500, "orders": 4}],
            "asks": [{"price": 620.65, "quantity": 500, "orders": 4}],
        }

        with patch("backend.services.paper_trading.market_data_service.fetch_quotes_bulk", new=AsyncMock(return_value={"SAREGAMA.NS": {"price": 760.0}})), \
             patch("backend.services.paper_trading.market_data_service.fetch_quote", new=AsyncMock(return_value={"price": 620.60})), \
             patch("backend.services.market_depth_service.market_depth_service.get_market_depth", new=AsyncMock(return_value=real_depth)):
            await PaperTradingService.evaluate_open_trades(db)
            await db.commit()

        await db.refresh(trade)
        assert trade.status == "OPEN"
        assert trade.closed_at is None
        assert trade.exit_reason is None
        assert trade.ratchet_stage == "INITIAL"
        assert float(trade.highest_price_recorded) == 622.50
        notifs = sync_s.execute(select(Notification)).scalars().all()
        assert len(notifs) == 0


@pytest.mark.asyncio
async def test_pending_buy_fill_deactivates_buy_proximity_and_alert_eval_cleans_open_holdings():
    """BUY fills must deactivate BUY_PROXIMITY alerts, and open BUY holdings skip PRE-BUY nags."""
    with _sqlite_db() as (db, sync_s):
        user = User(id=uuid.uuid4(), email="asian@stockai.com", name="Asian", hashed_password="x", is_active=True)
        db.add(user)
        asian_buy_alert = Alert(
            id=uuid.uuid4(),
            user_id=user.id,
            symbol="ASIANPAINT.NS",
            condition_type="BUY_PROXIMITY",
            condition_value=2608.58,
            message="ASIANPAINT.NS: ⚡ PRE-BUY ALERT! Price near ₹2608.58 is approaching Best Buy ₹2532.60 from above.",
            is_active=True,
        )
        pending_asian = PaperTrade(
            id=uuid.uuid4(),
            user_id=user.id,
            symbol="ASIANPAINT.NS",
            direction="BUY",
            order_type="SL",
            product_type="DELIVERY",
            quantity=10,
            stop_price=Decimal("2532.60"),
            status="PENDING",
            commission=Decimal("20.00"),
        )
        db.add_all([asian_buy_alert, pending_asian])
        await db.commit()

        with patch("backend.services.paper_trading.market_data_service.fetch_quotes_bulk", new=AsyncMock(return_value={"ASIANPAINT.NS": {"price": 2540.0}})), \
             patch("backend.services.market_depth_service.market_depth_service.get_market_depth", new=AsyncMock(return_value=None)), \
             patch("backend.services.paper_trading.event_bus.publish", new=AsyncMock()):
            filled = await PaperTradingService.evaluate_pending_orders(db)
            await db.commit()

        assert filled == 1
        assert pending_asian.status == "OPEN"
        assert asian_buy_alert.is_active is False

        # Simulate a legacy duplicate BUY_PROXIMITY alert left active for an already OPEN holding
        legacy_prebuy = Alert(
            id=uuid.uuid4(),
            user_id=user.id,
            symbol="ASIANPAINT.NS",
            condition_type="BUY_PROXIMITY",
            condition_value=2608.58,
            message="ASIANPAINT.NS: ⚡ PRE-BUY ALERT! Price near ₹2608.58 is approaching Best Buy ₹2532.60 from above.",
            is_active=True,
        )
        db.add(legacy_prebuy)
        await db.commit()

        class _SessionCM:
            async def __aenter__(self):
                return db

            async def __aexit__(self, *args):
                return False

        with patch("backend.core.database.AsyncSessionLocal", return_value=_SessionCM()), \
             patch("backend.services.market_data.market_data_service.fetch_quotes_bulk", new=AsyncMock(return_value={"ASIANPAINT.NS": {"price": 2576.3}})), \
             patch("backend.api.websocket.broadcast_alert", new=AsyncMock()):
            res = await _evaluate_alerts_async()

        assert res["triggered"] == 0
        assert legacy_prebuy.is_active is False


@pytest.mark.asyncio
async def test_screener_setup_dedup_sl_corridor_live_msg_and_spike_suppression():
    """
    1. Repeated /screener-setup calls upsert instead of multiplying 4x duplicates.
    2. STOP_LOSS_PROXIMITY must NOT fire simultaneously when SL is already breached (only STOP_LOSS_HIT fires).
    3. Notification formats live LTP instead of stale static threshold price, and deactivates hit alerts + siblings.
    4. Live-feed TARGET_HIT contradicted by fresh fetch_quote is suppressed.
    """
    with _sqlite_db() as (db, sync_s):
        user = User(id=uuid.uuid4(), email="dedup@stockai.com", name="Dedup", hashed_password="x", is_active=True)
        db.add(user)
        await db.commit()

        req = ScreenerAlertSetupRequest(
            symbol="TCS.NS",
            current_price=2560.0,
            best_buy_price=2530.0,
            target_price=2750.0,
            stop_loss=2537.45,
            proximity_pct=1.0,
        )
        with patch("backend.api.alerts.broadcast_alert", new=AsyncMock()):
            await setup_screener_coupled_alerts(req, current_user=user, db=db)
            await setup_screener_coupled_alerts(req, current_user=user, db=db)
            await db.commit()

        active_rows = sync_s.execute(select(Alert).where(Alert.user_id == user.id, Alert.is_active == True)).scalars().all()
        assert len(active_rows) == 5

        # Disable BUY_PROXIMITY for this test focus; add SAREGAMA TARGET_HIT to verify spike suppression
        for row in active_rows:
            if row.condition_type == "BUY_PROXIMITY":
                row.is_active = False
        saregama_hit = Alert(
            id=uuid.uuid4(),
            user_id=user.id,
            symbol="SAREGAMA.NS",
            condition_type="TARGET_HIT",
            condition_value=715.38,
            message="SAREGAMA.NS: 🎯 Target Reached at ₹715.38! Execute exit plan.",
            priority="HIGH",
            delivery_method="IN_APP",
            is_active=True,
        )
        db.add(saregama_hit)
        await db.commit()

        class _SessionCM:
            async def __aenter__(self):
                return db

            async def __aexit__(self, *args):
                return False

        bulk_quotes = {
            "TCS.NS": {"price": 2500.0, "source": "Fyers API"},
            "SAREGAMA.NS": {"price": 720.0, "source": "Fyers API"},  # glitched bulk quote
        }

        async def _verify_single(sym: str):
            if sym == "TCS.NS":
                return {"price": 2500.0, "source": "Yahoo"}
            return {"price": 620.60, "source": "Yahoo"}

        with patch("backend.core.database.AsyncSessionLocal", return_value=_SessionCM()), \
             patch("backend.services.market_data.market_data_service.fetch_quotes_bulk", new=AsyncMock(return_value=bulk_quotes)), \
             patch("backend.services.market_data.market_data_service.fetch_quote", side_effect=_verify_single), \
             patch("backend.api.websocket.broadcast_alert", new=AsyncMock()):
            res = await _evaluate_alerts_async()

        # Only TCS STOP_LOSS_HIT triggers (NOT STOP_LOSS_PROXIMITY, and NOT SAREGAMA glitch)
        assert res["triggered"] == 1
        assert saregama_hit.is_active is True

        tcs_sl_hit = next(a for a in active_rows if a.condition_type == "STOP_LOSS_HIT")
        tcs_sl_prox = next(a for a in active_rows if a.condition_type == "STOP_LOSS_PROXIMITY")
        assert tcs_sl_hit.is_active is False
        assert tcs_sl_prox.is_active is False

        notifs = sync_s.execute(select(Notification).where(Notification.category == "ALERT_TRIGGERED")).scalars().all()
        assert len(notifs) == 1
        assert "Live ₹2,500.00" in notifs[0].message


def test_fyers_stream_rejects_outlier_tick_spike():
    """Fyers WebSocket _on_tick must drop single-tick jumps >12% vs fresh quote or >22% vs prev_close."""
    svc = FyersStreamService()
    svc._symbol_map["NSE:SAREGAMA-EQ"] = "SAREGAMA.NS"
    _MEMORY_QUOTES.pop("SAREGAMA.NS", None)
    _MEMORY_QUOTE_TIMES.pop("SAREGAMA.NS", None)

    loop = MagicMock()
    loop.is_running.return_value = True
    svc._loop = loop

    with patch("asyncio.run_coroutine_threadsafe") as mock_rcts:
        # 1. Valid normal tick -> accepted
        svc._on_tick({"symbol": "NSE:SAREGAMA-EQ", "ltp": 620.60, "prev_close_price": 604.0})
        assert _MEMORY_QUOTES["SAREGAMA.NS"]["price"] == 620.60
        assert mock_rcts.call_count >= 1

        prev_calls = mock_rcts.call_count
        # 2. Sudden +16% outlier spike (₹720.00) -> rejected cleanly
        svc._on_tick({"symbol": "NSE:SAREGAMA-EQ", "ltp": 720.00, "prev_close_price": 604.0})
        assert _MEMORY_QUOTES["SAREGAMA.NS"]["price"] == 620.60
        assert mock_rcts.call_count == prev_calls

    _MEMORY_QUOTES.pop("SAREGAMA.NS", None)
    _MEMORY_QUOTE_TIMES.pop("SAREGAMA.NS", None)
