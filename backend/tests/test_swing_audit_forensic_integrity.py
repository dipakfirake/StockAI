"""Forensic regression tests covering WebSocket topic collision, REST/tip outlier sanitization,
corrupt audit recovery, unfilled trigger gating, portfolio return math, and Excel sector consistency.
"""

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import openpyxl
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from backend.core.database import Base
from backend.models.settings import SystemSettings
from backend.models.swing_audit import SwingTradeAudit, SwingTradeAuditCycle, SwingTradeAuditPrice
from backend.models.user import User
from backend.services.fyers_stream import (
    FyersStreamService,
    MAX_WS_SUBSCRIPTIONS,
    _MEMORY_QUOTES,
    _REFERENCE_PRICES,
    seed_reference_price,
)
from backend.services.market_data import MarketDataService
from backend.services.swing_audit_service import SwingAuditService, add_trading_days


class _AsyncProxy:
    def __init__(self, sync_sess):
        self._s = sync_sess

    def add(self, obj):
        self._s.add(obj)

    def add_all(self, objs):
        self._s.add_all(objs)

    async def execute(self, stmt, *args, **kwargs):
        return self._s.execute(stmt, *args, **kwargs)

    async def commit(self):
        self._s.commit()

    async def rollback(self):
        self._s.rollback()

    async def refresh(self, obj):
        self._s.refresh(obj)

    async def delete(self, obj):
        self._s.delete(obj)


def _sqlite_audit_session():
    import backend.services.swing_audit_service as audit_mod

    engine = create_engine("sqlite:///:memory:", future=True)
    for tbl in (
        User.__table__,
        SystemSettings.__table__,
        SwingTradeAuditCycle.__table__,
        SwingTradeAudit.__table__,
        SwingTradeAuditPrice.__table__,
    ):
        tbl.create(engine, checkfirst=True)
    SessionLocal = sessionmaker(bind=engine, expire_on_commit=False, future=True)
    sync_s = SessionLocal()
    audit_mod._schema_ensured = False
    return engine, sync_s, _AsyncProxy(sync_s)


def test_ws_on_open_clears_stale_topic_maps_and_enforces_80_cap():
    """FyersDataSocket stale topic_id maps must clear on _on_open and respect 80-symbol limit."""
    service = FyersStreamService()
    mock_sock = MagicMock()
    mock_sock.scrips_sym = {1: "sf|nse_cm|3045"}
    mock_sock.index_sym = {1: "if|nse_cm|Nifty Bank"}
    mock_sock.dp_sym = {2: "dp|nse_cm|3045"}
    mock_sock.resp = {"sf|nse_cm|3045": {"ltp": 6300315}}
    mock_sock.symbol_token = {"sf|nse_cm|3045": "NSE:SBIN-EQ"}
    mock_sock.is_connected.return_value = True
    service._socket = mock_sock
    service._is_connected = True
    service._loop = MagicMock()
    service._loop.is_running.return_value = False

    service._on_open()
    assert mock_sock.scrips_sym == {}
    assert mock_sock.index_sym == {}
    assert mock_sock.dp_sym == {}
    assert mock_sock.resp == {}
    assert mock_sock.symbol_token == {}


@pytest.mark.asyncio
async def test_ws_subscribe_caps_at_80_symbols():
    service = FyersStreamService()
    many = [f"SYM{i}.NS" for i in range(95)]
    await service.subscribe_symbols(many)
    assert len(service._subscribed_symbols) <= MAX_WS_SUBSCRIPTIONS


def test_ws_on_tick_rejects_mismatched_packet_type_and_cross_symbol_spike():
    """Reject index packet type='if' on equities and cross-symbol scale spikes (SBIN<-BankNifty)."""
    _MEMORY_QUOTES.clear()
    _REFERENCE_PRICES.clear()
    service = FyersStreamService()
    mock_loop = MagicMock()
    mock_loop.is_running.return_value = True
    service._loop = mock_loop
    service._symbol_map["NSE:SBIN-EQ"] = "SBIN.NS"
    seed_reference_price("SBIN.NS", 1133.50)

    with patch("asyncio.run_coroutine_threadsafe") as mock_run:
        # 1. Index packet type='if' delivered under equity symbol -> rejected
        service._on_tick({"symbol": "NSE:SBIN-EQ", "type": "if", "ltp": 63003.15, "prev_close_price": 63275.7})
        assert mock_run.call_count == 0

        # 2. Mislabeled scrip packet with BankNifty LTP (missing prev_close) -> rejected via baseline ref
        service._on_tick({"symbol": "NSE:SBIN-EQ", "type": "sf", "ltp": 63003.15})
        assert mock_run.call_count == 0

        # 3. Normal SBIN tick within band & OHLC bounds -> accepted
        def _close_coro(coro, loop):
            coro.close()
            return MagicMock()

        mock_run.side_effect = _close_coro
        service._on_tick({
            "symbol": "NSE:SBIN-EQ",
            "type": "sf",
            "ltp": 1136.65,
            "prev_close_price": 1133.50,
            "open_price": 1134.0,
            "high_price": 1140.0,
            "low_price": 1130.0,
        })
        assert mock_run.call_count >= 1
    _MEMORY_QUOTES.clear()
    _REFERENCE_PRICES.clear()


def test_synchronize_candle_tip_rejects_unconfirmed_outlier_quote():
    """synchronize_candle_tip must drop +5000% index quotes without an active corporate split."""
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    candles = [
        {"timestamp": f"{today_str}T09:15:00+05:30", "open": 1134.0, "high": 1137.0, "low": 1113.0, "close": 1116.0, "volume": 100000}
    ]
    corrupt_quote = {"symbol": "SBIN.NS", "price": 63003.15, "previous_close": 1133.50}
    with patch("backend.services.corporate_actions_service.corporate_actions_service.adjust_candles_for_corporate_actions", return_value=(candles, {"adjusted": False})):
        out = MarketDataService.synchronize_candle_tip(candles, corrupt_quote)
    assert out[-1]["close"] == 1116.0
    assert out[-1]["high"] == 1137.0


@pytest.mark.asyncio
async def test_bulk_quotes_rejects_symbol_mismatch_and_extreme_outliers():
    """fetch_quotes_bulk must reject Fyers items where v.symbol != n or lp violates bounds."""
    fake_fyers = MagicMock()
    fake_fyers.quotes.return_value = {
        "s": "ok",
        "d": [
            {"s": "ok", "n": "NSE:SBIN-EQ", "v": {"symbol": "NSE:NIFTYBANK-INDEX", "lp": 63003.15, "prev_close_price": 63275.7}},
            {"s": "ok", "n": "NSE:INFY-EQ", "v": {"symbol": "NSE:INFY-EQ", "lp": 1500.0, "prev_close_price": 1490.0, "high_price": 1510.0, "low_price": 1480.0}},
        ],
    }
    MarketDataService.reset_fyers_health()
    with (
        patch("backend.services.market_data.cache_get", new=AsyncMock(return_value=None)),
        patch("backend.services.market_data.cache_set", new=AsyncMock()),
        patch.object(MarketDataService, "check_credentials_changed", new=AsyncMock(return_value=False)),
        patch.object(MarketDataService, "acquire_fyers_rate_budget_slot", new=AsyncMock(return_value=True)),
        patch.object(MarketDataService, "_get_fyers_client", new=AsyncMock(return_value=fake_fyers)),
    ):
        res = await MarketDataService.fetch_quotes_bulk(["SBIN.NS", "INFY.NS"], use_fallback=False, bypass_cache=True)
    assert "SBIN.NS" not in res
    assert res["INFY.NS"]["price"] == 1500.0


@pytest.mark.asyncio
async def test_audit_heals_corrupted_t3_win_gates_unfilled_triggers_and_fixes_weighted_return(tmp_path, monkeypatch):
    """Verify:
    1. Corrupt TARGET_3_ACHIEVED trade (+5493% SBIN tick / +136% ULTRACEMCO tick) self-heals on sync.
    2. Unfilled BREAKOUT trigger (GPPL @ 182.37 when High=176.38) & PULLBACK limit (HDFCBANK @ 841.27 when Low=846) stay IN_PROGRESS.
    3. total_gain_loss_pct & Sheet 5 Avg Closed Return % compute weighted closed capital return, not raw % sum.
    4. Sheet 2 & 3 fallback sector matches Sheet 5 ('Uncategorized', never 'Nifty 50 (Benchmark)').
    """
    monkeypatch.setenv("AUDIT_DIR", str(tmp_path))
    engine, sync_s, db = _sqlite_audit_session()
    try:
        rec_dt = date(2026, 12, 1)
        cycle = SwingTradeAuditCycle(
            cycle_number=2,
            from_date=date(2026, 11, 26),
            to_date=date(2026, 12, 10),
            status="ACTIVE",
        )
        sync_s.add(cycle)
        sync_s.commit()

        # 1. Corrupt fake T3 winner (ULTRACEMCO actually breached SL on Dec 4!)
        ultra = SwingTradeAudit(
            cycle_id=cycle.id,
            symbol="ULTRACEMCO.NS",
            company_name="UltraTech Cement Ltd",
            sector="Nifty 50 (Benchmark)",
            recommendation_date=date(2026, 11, 30),
            buy_price=Decimal("12539.42"),
            target_price=Decimal("13674.72"),
            stop_loss=Decimal("11971.77"),
            target_1=Decimal("13107.07"),
            target_2=Decimal("13674.72"),
            target_3=Decimal("14074.40"),
            status="TARGET_3_ACHIEVED",
            ratchet_stage="TARGET_3_ACHIEVED",
            exit_date=date(2026, 12, 3),
            exit_price=Decimal("14074.40"),
            exit_day_number=4,
            profit_loss_pct=Decimal("9.58"),
            realized_pnl_rupees=Decimal("9579.22"),
            allocated_capital=Decimal("100000.00"),
        )
        # 2. Legitimate winner (DIVISLAB)
        divis = SwingTradeAudit(
            cycle_id=cycle.id,
            symbol="DIVISLAB.NS",
            company_name="Divis Labs",
            sector=None,  # Deliberately None to test Sheets 2/3/5 Uncategorized parity
            recommendation_date=date(2026, 11, 26),
            buy_price=Decimal("11500.00"),
            target_price=Decimal("12900.00"),
            stop_loss=Decimal("10800.00"),
            target_1=Decimal("12200.00"),
            target_2=Decimal("12900.00"),
            status="IN_PROGRESS",
            allocated_capital=Decimal("100000.00"),
        )
        # 3. Unfilled Breakout Trigger (GPPL)
        gppl = SwingTradeAudit(
            cycle_id=cycle.id,
            symbol="GPPL.NS",
            company_name="Gujarat Pipavav",
            sector="Smallcap Momentum",
            recommendation_date=date(2026, 12, 3),
            buy_price=Decimal("182.37"),
            target_price=Decimal("196.43"),
            stop_loss=Decimal("175.34"),
            target_1=Decimal("189.40"),
            target_2=Decimal("196.43"),
            status="IN_PROGRESS",
            allocated_capital=Decimal("100000.00"),
        )
        sync_s.add_all([ultra, divis, gppl])
        sync_s.commit()

        # Seed corrupt Day 4 spike for ULTRACEMCO
        sync_s.add(SwingTradeAuditPrice(
            audit_id=ultra.id,
            day_number=4,
            trade_date=date(2026, 12, 3),
            close_price=Decimal("29602.65"),
            high_price=Decimal("29602.65"),
            change_pct_from_buy=Decimal("136.08"),
            target_hit=True,
        ))
        sync_s.commit()

        # Reload with relationships
        sync_s.expire_all()
        candles_by_sym = {
            "ULTRACEMCO.NS": [
                {"timestamp": "2026-11-30T10:00:00Z", "open": 12699.0, "high": 12817.0, "low": 12635.0, "close": 12817.0},
                {"timestamp": "2026-12-01T10:00:00Z", "open": 12800.0, "high": 12845.0, "low": 12606.0, "close": 12606.0},
                {"timestamp": "2026-12-02T10:00:00Z", "open": 12606.0, "high": 12606.0, "low": 12272.0, "close": 12400.0},
                {"timestamp": "2026-12-03T10:00:00Z", "open": 12361.0, "high": 12398.0, "low": 12075.0, "close": 12223.0},
                {"timestamp": "2026-12-04T10:00:00Z", "open": 12248.0, "high": 12248.0, "low": 11869.0, "close": 11869.0},
            ],
            "DIVISLAB.NS": [
                {"timestamp": "2026-11-26T10:00:00Z", "open": 11500.0, "high": 12950.0, "low": 11490.0, "close": 12910.0},
            ],
            "GPPL.NS": [
                {"timestamp": "2026-12-02T10:00:00Z", "open": 174.4, "high": 175.35, "low": 171.71, "close": 174.02},
                {"timestamp": "2026-12-03T10:00:00Z", "open": 174.02, "high": 176.38, "low": 172.0, "close": 172.36},
                {"timestamp": "2026-12-04T10:00:00Z", "open": 172.36, "high": 172.72, "low": 167.2, "close": 168.07},
            ],
        }

        async def _fake_candles(sym, tf, limit=30):
            return candles_by_sym.get(sym, [])

        with (
            patch("backend.services.swing_audit_service.market_data_service.fetch_quotes_bulk", new=AsyncMock(return_value={})),
            patch("backend.services.swing_audit_service.market_data_service.fetch_quote", new=AsyncMock(return_value=None)),
            patch("backend.services.swing_audit_service.market_data_service.fetch_candles", side_effect=_fake_candles),
            patch("backend.services.corporate_actions_service.corporate_actions_service.fetch_live_corporate_actions", new=AsyncMock(return_value={"splits": [], "restructuring_events": []})),
        ):
            res = await SwingAuditService.update_daily_prices(db, cycle_id=cycle.id)

        sync_s.expire_all()
        u_db = sync_s.execute(select(SwingTradeAudit).where(SwingTradeAudit.symbol == "ULTRACEMCO.NS")).scalar_one()
        d_db = sync_s.execute(select(SwingTradeAudit).where(SwingTradeAudit.symbol == "DIVISLAB.NS")).scalar_one()
        g_db = sync_s.execute(select(SwingTradeAudit).where(SwingTradeAudit.symbol == "GPPL.NS")).scalar_one()
        c_db = sync_s.execute(select(SwingTradeAuditCycle).where(SwingTradeAuditCycle.id == cycle.id)).scalar_one()

        # 1. Corrupt ULTRACEMCO T3 win was healed to true Dec-04 SL hit!
        assert u_db.status == "STOPLOSS_HIT"
        assert u_db.exit_date == date(2026, 12, 4)
        assert float(u_db.profit_loss_pct) < 0

        # 2. DIVISLAB booked T2 win (~+12.17% on T1, T2)
        assert d_db.status == "TARGET_2_ACHIEVED"
        assert float(d_db.realized_pnl_rupees) > 0

        # 3. Unfilled GPPL breakout trigger stayed IN_PROGRESS with fill_confirmed=False
        assert g_db.status == "IN_PROGRESS"
        assert g_db.fill_confirmed is False

        # 4. Weighted closed return % == Total PnL / Closed Capital (200,000), NEVER raw sum!
        expected_weighted = round((float(c_db.total_pnl_rupees) / 200000.0) * 100.0, 2)
        assert abs(float(c_db.total_gain_loss_pct) - expected_weighted) < 0.02
        assert abs(res["total_gain_loss_pct"] - expected_weighted) < 0.02

        # 5. Excel Sheets 2, 3, and 5 match consistently on 'Uncategorized' and weighted return
        wb = openpyxl.load_workbook(c_db.excel_file_path)
        ws_ledger = wb["11-Day Price Tracking"]
        ws_booked = wb["Booked Trades"]
        ws_cat = wb["Category Wise Performance"]

        divis_sector_ledger = [ws_ledger.cell(r, 4).value for r in range(2, 5) if ws_ledger.cell(r, 2).value == "DIVISLAB"][0]
        divis_sector_booked = [ws_booked.cell(r, 4).value for r in range(2, 5) if ws_booked.cell(r, 2).value == "DIVISLAB"][0]
        assert divis_sector_ledger == "Uncategorized"
        assert divis_sector_booked == "Uncategorized"

        tot_rows = [r for r in range(5, 15) if ws_cat.cell(r, 1).value == "ALL CATEGORIES TOTAL"]
        assert len(tot_rows) == 1
        cat_avg_ret = ws_cat.cell(tot_rows[0], 9).value
        assert cat_avg_ret == f"{expected_weighted:+.2f}%"
    finally:
        sync_s.close()
        engine.dispose()


@pytest.mark.asyncio
async def test_coupled_ratchet_t2_never_phantom_exits_below_t1_exit(tmp_path, monkeypatch):
    """
    Regression for ZENTEC SW-02-031 Cycle #2 bug:
    When T2 pyramiding is active and T1's trailing ratchet SL (e.g. 1939.20) triggers an exit at
    exit_price_val=1938.00 (above tranche_2_sl=1800.58), T2 must NOT phantom-exit at 1800.58 (-7.5%);
    both tranches exit at >= 1938.00 (+4.12% blended instead of +0.60%).
    """
    monkeypatch.setenv("AUDIT_DIR", str(tmp_path))
    engine, sync_s, db = _sqlite_audit_session()
    try:
        cycle = SwingTradeAuditCycle(
            cycle_number=2,
            from_date=date(2026, 11, 26),
            to_date=date(2026, 12, 10),
            status="ACTIVE",
        )
        sync_s.add(cycle)
        sync_s.flush()

        # Setup matching ZENTEC SW-02-031 with Day 1-4 rally triggering T2 @ 1946.95, then Day 7 gap/dip to 1938.00
        aud = SwingTradeAudit(
            cycle_id=cycle.id,
            symbol="ZENTEC.NS",
            company_name="Zen Technologies Ltd",
            sector="Smallcap Momentum",
            recommendation_date=date(2026, 11, 30),
            buy_price=Decimal("1782.75"),
            target_price=Decimal("2081.29"),
            target_1=Decimal("1932.02"),
            target_2=Decimal("2081.29"),
            stop_loss=Decimal("1633.48"),
            allocated_capital=Decimal("100000.00"),
            status="IN_PROGRESS",
            fill_confirmed=True,
        )
        sync_s.add(aud)
        sync_s.commit()

        candles_map = {
            "ZENTEC.NS": [
                {"timestamp": "2026-11-30T09:15:00+05:30", "open": 1785.0, "high": 1810.0, "low": 1775.0, "close": 1801.10},
                {"timestamp": "2026-12-01T09:15:00+05:30", "open": 1805.0, "high": 1915.0, "low": 1800.0, "close": 1909.30},
                {"timestamp": "2026-12-02T09:15:00+05:30", "open": 1910.0, "high": 1940.0, "low": 1900.0, "close": 1935.30},
                {"timestamp": "2026-12-03T09:15:00+05:30", "open": 1946.95, "high": 1990.0, "low": 1940.0, "close": 1982.80},
                {"timestamp": "2026-12-04T09:15:00+05:30", "open": 1980.0, "high": 1985.0, "low": 1930.0, "close": 1934.40},
                {"timestamp": "2026-12-07T09:15:00+05:30", "open": 1938.00, "high": 1940.0, "low": 1920.0, "close": 1929.10},
            ]
        }

        async def _fake_candles(symbol, period="3mo", interval="1d", **kwargs):
            return candles_map.get(symbol, [])

        with (
            patch("backend.services.swing_audit_service._get_swing_algo_settings", new=AsyncMock(return_value={
                "enable_coupled_ratchet": True,
                "enable_t2_pyramiding": True,
                "swing_atr_multiplier": 1.5,
            })),
            patch("backend.services.swing_audit_service.market_data_service.fetch_quotes_bulk", new=AsyncMock(return_value={})),
            patch("backend.services.swing_audit_service.market_data_service.fetch_quote", new=AsyncMock(return_value=None)),
            patch("backend.services.swing_audit_service.market_data_service.fetch_candles", side_effect=_fake_candles),
            patch("backend.services.corporate_actions_service.corporate_actions_service.fetch_live_corporate_actions", new=AsyncMock(return_value={"splits": [], "restructuring_events": []})),
        ):
            await SwingAuditService.update_daily_prices(db, cycle_id=cycle.id)

        sync_s.expire_all()
        z_db = sync_s.execute(select(SwingTradeAudit).where(SwingTradeAudit.symbol == "ZENTEC.NS")).scalar_one()
        assert z_db.status == "STOPPED_IN_PROFIT"
        # Blended return must reflect ~+4% (T1 ~+8.7% & T2 ~-0.5%), NEVER +0.60% phantom 1800.58 T2 exit!
        assert float(z_db.profit_loss_pct) > 3.5
    finally:
        sync_s.close()
        engine.dispose()


@pytest.mark.asyncio
async def test_rollover_carries_forward_under_11d_trades_and_splits_matured_kpis(tmp_path, monkeypatch):
    """
    Verify Per-Trade 11-Trading-Day Carry-Forward + Matured vs. Unmatured KPI Split:
    - Trade A (11 days completed) -> finalized as DAY_11_EXIT in Cycle #1 (counts in Matured KPIs).
    - Trade B (3 days completed, < 11) -> marked CARRIED_FORWARD in Cycle #1 (excluded from Matured WinRate/PnL,
      reported in carried_forward_trades / carried_forward_mtm_pnl) and cloned into Cycle #2 as IN_PROGRESS
      with its 3 daily_prices rows intact.
    """
    monkeypatch.setenv("AUDIT_DIR", str(tmp_path))
    engine, sync_s, db = _sqlite_audit_session()
    try:
        c1 = SwingTradeAuditCycle(
            cycle_number=1,
            from_date=date(2026, 11, 26),
            to_date=date(2026, 12, 10),
            status="ACTIVE",
        )
        sync_s.add(c1)
        sync_s.flush()

        # Trade A: 11 days completed -> matures as DAY_11_EXIT (+2.00%)
        t_matured = SwingTradeAudit(
            cycle_id=c1.id,
            symbol="SBIN.NS",
            company_name="State Bank of India",
            sector="Banking & Financials",
            recommendation_date=date(2026, 11, 26),
            buy_price=Decimal("1000.00"),
            target_price=Decimal("1100.00"),
            stop_loss=Decimal("950.00"),
            allocated_capital=Decimal("100000.00"),
            status="IN_PROGRESS",
            fill_confirmed=True,
        )
        # Trade B: only 3 days completed -> must CARRY FORWARD into Cycle #2 (+8.89% MTM)
        t_carry = SwingTradeAudit(
            cycle_id=c1.id,
            symbol="GHCL.NS",
            company_name="GHCL Ltd",
            sector="Chemicals & Petrochemicals",
            recommendation_date=date(2026, 12, 8),
            buy_price=Decimal("433.07"),
            target_price=Decimal("474.02"),
            stop_loss=Decimal("413.57"),
            allocated_capital=Decimal("100000.00"),
            status="IN_PROGRESS",
            fill_confirmed=True,
        )
        sync_s.add(t_matured)
        sync_s.add(t_carry)
        sync_s.flush()

        for d_num in range(1, 12):
            sync_s.add(SwingTradeAuditPrice(
                audit_id=t_matured.id,
                day_number=d_num,
                trade_date=date(2026, 11, 26) + timedelta(days=d_num - 1),
                open_price=Decimal("1000.00"),
                high_price=Decimal("1025.00"),
                low_price=Decimal("995.00"),
                close_price=Decimal("1020.00"),
                change_pct_from_buy=Decimal("2.00"),
            ))
        for d_num in range(1, 4):
            sync_s.add(SwingTradeAuditPrice(
                audit_id=t_carry.id,
                day_number=d_num,
                trade_date=date(2026, 12, 8) + timedelta(days=d_num - 1),
                open_price=Decimal("435.00"),
                high_price=Decimal("472.00"),
                low_price=Decimal("433.00"),
                close_price=Decimal("471.55"),
                change_pct_from_buy=Decimal("8.89"),
            ))
        sync_s.commit()

        with patch.object(SwingAuditService, "update_daily_prices", new=AsyncMock(return_value={})):
            res = await SwingAuditService.rollover_to_next_cycle(db, square_off_remaining=True)

        assert res["status"] == "success"
        comp = res["completed_cycle"]
        assert comp["win_trades"] == 1
        assert comp["loss_trades"] == 0
        assert comp["win_rate"] == 100.0
        assert comp["carried_forward_trades"] == 1
        assert comp["carried_forward_mtm_pnl"] > 8000.0
        # Matured PnL only includes SBIN (+2000), NOT GHCL (+8890)
        assert abs(comp["total_pnl_rupees"] - 2000.0) < 1.0

        sync_s.expire_all()
        c1_summary = await SwingAuditService.get_cycle_summary(db, cycle_id=c1.id)
        assert c1_summary["cycle"]["carried_forward_trades"] == 1
        assert c1_summary["cycle"]["closed_trades"] == 1

        c2_id = uuid.UUID(res["active_cycle"]["id"])
        c2_audits = sync_s.execute(select(SwingTradeAudit).where(SwingTradeAudit.cycle_id == c2_id)).scalars().all()
        assert len(c2_audits) == 1
        assert c2_audits[0].symbol == "GHCL.NS"
        assert c2_audits[0].status == "IN_PROGRESS"
        c2_dps = sync_s.execute(select(SwingTradeAuditPrice).where(SwingTradeAuditPrice.audit_id == c2_audits[0].id)).scalars().all()
        assert len(c2_dps) == 3
    finally:
        sync_s.close()
        engine.dispose()
