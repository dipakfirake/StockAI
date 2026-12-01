from __future__ import annotations

import contextlib
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import openpyxl
import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from backend.core.database import Base
from backend.data.ingestion import bhavcopy_service as bhav_mod
from backend.data.ingestion.bhavcopy_service import BhavcopyService
from backend.models.candle import Candle
from backend.models.stock import Stock
from backend.models.swing_audit import SwingTradeAudit, SwingTradeAuditCycle
from backend.services.ai_engine import ai_engine_service
from backend.services.corporate_actions_service import (
    classify_corporate_event_text,
    corporate_actions_service,
)
from backend.services.market_data import MarketDataService
from backend.services.ml.feature_engineering import engineer_features
from backend.services.screener import ScreenerService
from backend.services.swing_audit_service import SwingAuditService, add_trading_days


class _SyncToAsyncSessionBridge:
    def __init__(self, session: Session):
        self._s = session

    def get_bind(self):
        return self._s.get_bind()

    def add(self, obj):
        self._s.add(obj)

    def add_all(self, objs):
        self._s.add_all(objs)

    async def execute(self, stmt, params=None):
        if params is not None:
            return self._s.execute(stmt, params)
        return self._s.execute(stmt)

    async def commit(self):
        self._s.commit()

    async def rollback(self):
        self._s.rollback()


def test_corporate_event_classification_bonus_split_demerger_rights():
    bonus = classify_corporate_event_text("Tech Mahindra Ltd declares Bonus Issue in the ratio 1:1", ex_date="2026-12-01")
    assert bonus is not None
    assert bonus["event_type"] == "BONUS"
    assert pytest.approx(bonus["factor"], rel=1e-4) == 0.5

    split = classify_corporate_event_text("Stock Split from Rs 10/- to Rs 2/- per share", ex_date="2026-11-20")
    assert split is not None
    assert split["event_type"] == "SPLIT"
    assert pytest.approx(split["factor"], rel=1e-4) == 0.2

    demerger = classify_corporate_event_text("Vedanta Limited vertical Demerger scheme receives NCLT nod")
    assert demerger is not None
    assert demerger["event_type"] == "DEMERGER"

    merger = classify_corporate_event_text("Board approves Amalgamation & Merger of subsidiary")
    assert merger is not None
    assert merger["event_type"] == "MERGER"

    rights = classify_corporate_event_text("Company fixes record date for 1:4 Rights Issue")
    assert rights is not None
    assert rights["event_type"] == "RIGHTS_ISSUE"


def test_techm_bonus_and_vedanta_demerger_ml_dl_continuity():
    base_dt = date(2026, 7, 1)
    techm_bars = []
    p = 1350.0
    for i in range(118):
        d = base_dt + timedelta(days=i)
        p += 2.5
        techm_bars.append({
            "timestamp": datetime(d.year, d.month, d.day, 10, 0, tzinfo=timezone.utc).isoformat(),
            "open": round(p * 0.995, 2),
            "high": round(p * 1.01, 2),
            "low": round(p * 0.99, 2),
            "close": round(p, 2),
            "volume": 1_000_000,
        })
    # Day 119: 1:1 Ex-Bonus (-50% overnight price adjustment in market, +3% post-bonus gain)
    ex_d = base_dt + timedelta(days=118)
    post_p = round(p * 0.5 * 1.03, 2)
    techm_bars.append({
        "timestamp": datetime(ex_d.year, ex_d.month, ex_d.day, 10, 0, tzinfo=timezone.utc).isoformat(),
        "open": round(p * 0.5, 2),
        "high": round(post_p * 1.01, 2),
        "low": round(p * 0.495, 2),
        "close": post_p,
        "volume": 2_200_000,
    })

    # 1. Verify Feature Engineering automatically normalizes bonus drop before ML/DL training/scoring
    df = pd.DataFrame([
        {
            "Date": datetime.fromisoformat(b["timestamp"]),
            "Open": b["open"],
            "High": b["high"],
            "Low": b["low"],
            "Close": b["close"],
            "Volume": b["volume"],
        }
        for b in techm_bars
    ])
    feats = engineer_features(df)
    assert float(feats["price_return_20d"].iloc[-1]) > 0.0
    assert float(feats["rsi_14"].iloc[-1]) > 50.0

    # 2. Verify live synchronize_candle_tip normalizes pre-bonus history on ex-bonus morning
    pre_bonus_only = techm_bars[:-1]
    ex_quote = {
        "symbol": "TECHM.NS",
        "price": post_p,
        "previous_close": round(p * 0.5, 2),
        "high": round(post_p * 1.01, 2),
        "low": round(p * 0.495, 2),
        "open": round(p * 0.5, 2),
        "volume": 2_200_000,
    }
    synced = MarketDataService.synchronize_candle_tip(pre_bonus_only, ex_quote)
    # Previous bar (~1645) should now be ~822.5 (0.50x normalized), not unadjusted ~1645!
    assert synced[-1]["close"] < 900.0
    assert synced[-1]["volume"] >= 1_800_000

    # 3. Verify AI engine (LightGBM + BiLSTM + Transformer) gives matching probabilities
    # on 1:1 Ex-Bonus (-50%) candles vs an equivalent bonus-free continuous trajectory.
    from backend.services.indicators import indicator_service
    adj_techm, adj_meta = corporate_actions_service.adjust_candles_for_corporate_actions(techm_bars, symbol="TECHM.NS")
    assert adj_meta["adjusted"] is True
    ind_bonus = indicator_service.compute_all(adj_techm)

    ideal_continuous = [dict(b) for b in techm_bars[:-1]] + [{
        **techm_bars[-1],
        "open": round(p, 2),
        "high": round(post_p * 2.0 * 1.01, 2),
        "low": round(p * 0.99, 2),
        "close": round(post_p * 2.0, 2),
        "volume": 1_100_000,
    }]
    ind_ideal = indicator_service.compute_all(ideal_continuous)

    ai_bonus = ai_engine_service.score(indicators=ind_bonus, symbol="TECHM.NS", candles=techm_bars, compute_shap=False)
    ai_ideal = ai_engine_service.score(indicators=ind_ideal, symbol="TECHM.NS", candles=ideal_continuous, compute_shap=False)
    assert ai_bonus.get("corporate_action_adjusted") is True
    assert pytest.approx(ai_bonus["probabilities"]["buy"], abs=0.03) == ai_ideal["probabilities"]["buy"]
    assert pytest.approx(ai_bonus["probabilities"]["sell"], abs=0.03) == ai_ideal["probabilities"]["sell"]
    assert ind_bonus["price_return_20d"] > 0.0

    # 4. Verify Vedanta Demerger step (-32% spin-off value) normalizes when corroborated by Demerger event
    vedl_bars = []
    vp = 450.0
    for i in range(60):
        d = base_dt + timedelta(days=i)
        vp += 0.5
        vedl_bars.append({
            "timestamp": datetime(d.year, d.month, d.day, 10, 0, tzinfo=timezone.utc).isoformat(),
            "open": vp * 0.995,
            "high": vp * 1.01,
            "low": vp * 0.99,
            "close": vp,
            "volume": 800_000,
        })
    dem_dt = base_dt + timedelta(days=60)
    vedl_bars.append({
        "timestamp": datetime(dem_dt.year, dem_dt.month, dem_dt.day, 10, 0, tzinfo=timezone.utc).isoformat(),
        "open": vp * 0.68,
        "high": vp * 0.70,
        "low": vp * 0.67,
        "close": vp * 0.69,
        "volume": 1_500_000,
    })
    corp_ev = {
        "splits": [],
        "restructuring_events": [
            {"event_type": "DEMERGER", "ex_date": dem_dt.isoformat(), "subject": "Vedanta Demerger"}
        ],
        "news_events": [],
    }
    adj_vedl, meta_vedl = corporate_actions_service.adjust_candles_for_corporate_actions(
        vedl_bars, symbol="VEDL.NS", corp_actions=corp_ev
    )
    assert meta_vedl["adjusted"] is True
    assert "DEMERGER" in meta_vedl["event_types"]
    assert any("Demerger" in b for b in meta_vedl["badges"])
    assert adj_vedl[-2]["close"] < vp * 0.75


@pytest.mark.asyncio
async def test_bhavcopy_high_profit_near_best_buy_funnel_and_screener_ranking():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine, tables=[Stock.__table__, Candle.__table__])
    sync_factory = sessionmaker(bind=engine, expire_on_commit=False)

    @contextlib.asynccontextmanager
    async def _async_session_factory():
        with sync_factory() as s:
            yield _SyncToAsyncSessionBridge(s)

    end_dt = date.today()
    with sync_factory() as db:
        stocks = [
            Stock(symbol="DISCOUNTBUY.NS", name="Discount Quality", exchange="NSE", is_active=True, last_close=118.0, delivery_pct=58.0, avg_turnover_cr=25.0, last_bhavcopy_date=end_dt.isoformat()),
            Stock(symbol="EXTENDED.NS", name="Extended High", exchange="NSE", is_active=True, last_close=165.0, delivery_pct=40.0, avg_turnover_cr=20.0, last_bhavcopy_date=end_dt.isoformat()),
            Stock(symbol="FALLINGKNIFE.NS", name="Broken Downtrend", exchange="NSE", is_active=True, last_close=65.0, delivery_pct=25.0, avg_turnover_cr=15.0, last_bhavcopy_date=end_dt.isoformat()),
        ]
        candles = []
        # DISCOUNTBUY: steady uptrend from 95 -> 124, then mild pullback to ~118 right at/below 21-EMA
        for i in range(70):
            d = end_dt - timedelta(days=69 - i)
            ts = datetime(d.year, d.month, d.day, 10, 0, tzinfo=timezone.utc)
            c = 95.0 + (i * 0.45 if i < 65 else (65 * 0.45) - (i - 64) * 1.1)
            candles.append(Candle(symbol="DISCOUNTBUY.NS", timeframe="1d", timestamp=ts, open=Decimal(str(round(c, 2))), high=Decimal(str(round(c * 1.02, 2))), low=Decimal(str(round(c * 0.985, 2))), close=Decimal(str(round(c, 2))), volume=400_000))
            # EXTENDED: vertical parabolic run far above 21-EMA
            ce = 100.0 + (i * 0.92)
            candles.append(Candle(symbol="EXTENDED.NS", timeframe="1d", timestamp=ts, open=Decimal(str(round(ce, 2))), high=Decimal(str(round(ce * 1.01, 2))), low=Decimal(str(round(ce * 0.99, 2))), close=Decimal(str(round(ce, 2))), volume=300_000))
            # FALLINGKNIFE: severe downtrend below EMA50 & EMA200
            cf = 140.0 - (i * 1.08)
            candles.append(Candle(symbol="FALLINGKNIFE.NS", timeframe="1d", timestamp=ts, open=Decimal(str(round(cf, 2))), high=Decimal(str(round(cf * 1.01, 2))), low=Decimal(str(round(cf * 0.99, 2))), close=Decimal(str(round(cf, 2))), volume=250_000))

        db.add_all(stocks)
        db.add_all(candles)
        db.commit()

    with patch.object(bhav_mod, "AsyncSessionLocal", _async_session_factory):
        shortlisted, _ = await BhavcopyService.run_high_profit_near_best_buy_funnel(limit=50)

    engine.dispose()
    syms = [item["symbol"] for item in shortlisted]
    assert "FALLINGKNIFE.NS" not in syms
    assert syms[0] == "DISCOUNTBUY.NS"

    # Now verify Stage 3 screener ranking on ALL_INDIA_HIGH_PROFIT puts CMP <= Best Buy + high upside first
    mock_shortlist = [{"symbol": f"HP{i:02d}.NS", "delivery_pct": 52.0, "avg_turnover_cr": 18.0, "exchange": "NSE"} for i in range(12)]
    mock_bars = {
        item["symbol"]: [
            {"timestamp": (datetime.now(timezone.utc) - timedelta(days=65 - j)).isoformat(), "open": 100.0, "high": 102.0, "low": 99.0, "close": 101.0, "volume": 150000}
            for j in range(65)
        ]
        for item in mock_shortlist
    }
    mock_quotes = {item["symbol"]: {"symbol": item["symbol"], "price": 105.0, "previous_close": 104.0} for item in mock_shortlist}

    async def _fake_analyze(sym, force_refresh=False, prefetched_quote=None, prefetched_nifty_indicators=None, prefetched_candles=None):
        is_discount = sym in ("HP02.NS", "HP05.NS")
        best_buy = 107.0 if is_discount else 99.0
        target = 122.0 if sym == "HP05.NS" else 115.0
        gain = ((target - best_buy) / best_buy) * 100.0
        return {
            "symbol": sym,
            "name": sym,
            "action": "BUY",
            "total_score": 82.0 if sym == "HP05.NS" else 76.0,
            "is_below_best_buy": 105.0 <= best_buy,
            "best_buy_gap_pct": round(((105.0 - best_buy) / best_buy) * 100.0, 2),
            "high_profit_rank_score": 95.0 if sym == "HP05.NS" else (85.0 if is_discount else 62.0),
            "qualitative_summary": ["Quality Fundamentals", "ML/DL BUY 76%"],
            "trade_plan": {
                "current_price": 105.0,
                "best_buy_price": best_buy,
                "stop_loss": 96.0,
                "target_price": target,
                "expected_gain_pct": round(gain, 2),
                "reward_to_risk": 2.6,
            },
        }

    with (
        patch("backend.services.screener.cache_get", new=AsyncMock(return_value=None)),
        patch("backend.services.screener.cache_set", new=AsyncMock(return_value=True)),
        patch("backend.data.ingestion.bhavcopy_service.bhavcopy_service.run_local_vectorized_funnel", new=AsyncMock(return_value=(mock_shortlist, mock_bars))),
        patch("backend.services.screener.market_data_service.fetch_quotes_bulk", new=AsyncMock(return_value=mock_quotes)) as bulk_mock,
        patch("backend.services.screener.market_data_service.fetch_candles", new=AsyncMock(return_value=mock_bars["HP00.NS"])),
        patch.object(ScreenerService, "_analyze_symbol", side_effect=_fake_analyze),
        patch("backend.services.groq_service.groq_service.generate_completion", new=AsyncMock()) as groq_mock,
    ):
        res = await ScreenerService.run_screener(sector="ALL_INDIA_HIGH_PROFIT", force_refresh=True)

    assert bulk_mock.await_count == 1
    assert groq_mock.await_count == 0
    assert res["summary"]["rank_mode"] == "HIGH_PROFIT_NEAR_BEST_BUY"
    assert res["summary"]["below_best_buy_count"] == 2
    assert res["buy_stocks"][0]["symbol"] == "HP05.NS"
    assert res["buy_stocks"][1]["symbol"] == "HP02.NS"


@pytest.mark.asyncio
async def test_swing_audit_bonus_and_excel_corporate_actions_sheet(tmp_path: Path):
    today = date.today()
    rec_dt = today - timedelta(days=4)
    cycle = SwingTradeAuditCycle(
        id=uuid.uuid4(),
        cycle_number=7,
        from_date=rec_dt,
        to_date=add_trading_days(rec_dt, 11),
        status="ACTIVE",
        total_trades=1,
    )
    audit = SwingTradeAudit(
        id=uuid.uuid4(),
        cycle_id=cycle.id,
        symbol="TECHM.NS",
        company_name="Tech Mahindra Ltd",
        sector="IT & Technology",
        recommendation_date=rec_dt,
        buy_price=Decimal("1600.00"),
        target_price=Decimal("1760.00"),
        stop_loss=Decimal("1520.00"),
        target_1=Decimal("1680.00"),
        target_2=Decimal("1760.00"),
        target_3=Decimal("1850.00"),
        reward_to_risk=Decimal("2.00"),
        total_score=Decimal("81.00"),
        status="IN_PROGRESS",
        allocated_capital=Decimal("100000.00"),
    )
    audit.daily_prices = []
    cycle.audits = [audit]

    # Pre-bonus bars Day 1..3 around 1600, followed by Day 4 1:1 Ex-Bonus (805..832)
    candles_series = []
    for k in range(3):
        d = rec_dt + timedelta(days=k)
        candles_series.append({
            "timestamp": datetime(d.year, d.month, d.day, 10, 0, tzinfo=timezone.utc).isoformat(),
            "open": 1605.0,
            "high": 1625.0,
            "low": 1595.0,
            "close": 1615.0,
            "volume": 900_000,
        })
    ex_d = rec_dt + timedelta(days=3)
    candles_series.append({
        "timestamp": datetime(ex_d.year, ex_d.month, ex_d.day, 10, 0, tzinfo=timezone.utc).isoformat(),
        "open": 805.0,
        "high": 835.0,
        "low": 798.0,
        "close": 830.0,
        "volume": 2_000_000,
    })

    mock_db = MagicMock()
    mock_db.execute = AsyncMock()
    mock_db.commit = AsyncMock()
    mock_db.refresh = AsyncMock()
    mock_db.rollback = AsyncMock()
    mock_db.flush = AsyncMock()

    exec_cycle = MagicMock()
    exec_cycle.scalars.return_value.first.return_value = cycle
    exec_audits = MagicMock()
    exec_audits.scalars.return_value.all.return_value = [audit]

    mock_db.execute.side_effect = [
        MagicMock(),   # ensure_swing_audit_schema / misc
        exec_cycle,    # cycle select
        exec_audits,   # audits select
    ]

    with (
        patch("backend.services.swing_audit_service.ensure_swing_audit_schema", new=AsyncMock()),
        patch("backend.services.swing_audit_service._get_swing_algo_settings", new=AsyncMock(return_value={"coupled_ratchet_enabled": True, "swing_capital_per_trade": 100000.0})),
        patch("backend.services.swing_audit_service.market_data_service.fetch_quotes_bulk", new=AsyncMock(return_value={"TECHM.NS": {"price": 830.0, "previous_close": 807.5, "open": 805.0}})),
        patch("backend.services.swing_audit_service.market_data_service.fetch_candles", new=AsyncMock(return_value=candles_series)),
        patch("backend.services.corporate_actions_service.corporate_actions_service.fetch_live_corporate_actions", new=AsyncMock(return_value={"splits": [{"event_type": "BONUS", "ex_date": ex_d.isoformat(), "factor": 0.5}], "restructuring_events": []})),
        patch("backend.services.swing_audit_service.SwingAuditService.generate_excel_workbook", new=AsyncMock(return_value=tmp_path / "audit.xlsx")),
    ):
        mock_db.execute.side_effect = [exec_cycle, exec_audits]
        res = await SwingAuditService.update_daily_prices(mock_db, cycle_id=cycle.id)

    assert res["updated_count"] == 1
    assert audit.status != "STOPLOSS_HIT"
    assert pytest.approx(float(audit.buy_price), rel=1e-2) == 800.0
    assert pytest.approx(float(audit.stop_loss), rel=1e-2) == 760.0
    assert "[CA_ADJ:" in (audit.notes or "")

    # Now verify Excel export preserves 32 ledger columns + generates Sheet 4 Corporate Actions & Splits
    mock_db_xl = MagicMock()
    mock_db_xl.commit = AsyncMock()
    exec_cycle_xl = MagicMock()
    exec_cycle_xl.scalars.return_value.first.return_value = cycle
    mock_db_xl.execute = AsyncMock(return_value=exec_cycle_xl)

    with (
        patch("backend.services.swing_audit_service.ensure_swing_audit_schema", new=AsyncMock()),
        patch("backend.services.swing_audit_service.get_audit_dir", return_value=tmp_path),
    ):
        xl_path = await SwingAuditService.generate_excel_workbook(mock_db_xl, cycle.id)

    assert xl_path is not None and xl_path.exists()
    wb = openpyxl.load_workbook(xl_path)
    assert len([c.value for c in wb["11-Day Price Tracking"][1]]) == 32
    assert "Corporate Actions & Splits" in wb.sheetnames
    ws_ca = wb["Corporate Actions & Splits"]
    ca_cells = [ws_ca.cell(row=2, column=col).value for col in range(1, 10)]
    assert ca_cells[0] == "TECHM"
    assert float(ca_cells[6]) == 1600.0
    assert pytest.approx(float(ca_cells[7]), rel=1e-2) == 800.0


@pytest.mark.asyncio
async def test_recover_previously_closed_bonus_stoploss_and_category_wise_excel_sheet(tmp_path: Path):
    rec_dt = date(2026, 11, 27)
    cycle = SwingTradeAuditCycle(
        id=uuid.uuid4(),
        cycle_number=2,
        from_date=date(2026, 11, 26),
        to_date=date(2026, 12, 10),
        status="ACTIVE",
        total_trades=2,
    )
    # Exact reproduction of TECHM premature STOPLOSS_HIT from 1:1 bonus (-49.12%)
    techm_audit = SwingTradeAudit(
        id=uuid.uuid4(),
        cycle_id=cycle.id,
        symbol="TECHM.NS",
        company_name="Tech Mahindra Ltd",
        sector="IT & Technology",
        recommendation_date=rec_dt,
        buy_price=Decimal("1831.07"),
        target_price=Decimal("2063.89"),
        stop_loss=Decimal("1714.66"),
        target_1=Decimal("1947.48"),
        target_2=Decimal("2063.89"),
        status="STOPLOSS_HIT",
        exit_date=rec_dt,
        exit_price=Decimal("931.65"),
        exit_day_number=1,
        profit_loss_pct=Decimal("-49.12"),
        realized_pnl_rupees=Decimal("-49120.00"),
        allocated_capital=Decimal("100000.00"),
    )
    techm_audit.daily_prices = []

    sbin_audit = SwingTradeAudit(
        id=uuid.uuid4(),
        cycle_id=cycle.id,
        symbol="SBIN.NS",
        company_name="State Bank of India",
        sector="Banking & Financials",
        recommendation_date=date(2026, 11, 26),
        buy_price=Decimal("1126.36"),
        target_price=Decimal("1254.98"),
        stop_loss=Decimal("1062.05"),
        status="TARGET_ACHIEVED",
        exit_date=date(2026, 11, 30),
        exit_price=Decimal("1255.00"),
        exit_day_number=3,
        profit_loss_pct=Decimal("11.42"),
        realized_pnl_rupees=Decimal("11420.00"),
        allocated_capital=Decimal("100000.00"),
    )
    sbin_audit.daily_prices = []
    cycle.audits = [techm_audit, sbin_audit]

    techm_candles = [
        {"timestamp": "2026-11-27T10:00:00+00:00", "open": 900.0, "high": 925.0, "low": 895.0, "close": 906.95, "volume": 2_000_000},
        {"timestamp": "2026-11-30T10:00:00+00:00", "open": 910.0, "high": 935.0, "low": 905.0, "close": 931.65, "volume": 1_800_000},
        {"timestamp": "2026-12-01T10:00:00+00:00", "open": 930.0, "high": 942.0, "low": 922.0, "close": 938.00, "volume": 1_700_000},
    ]

    mock_db = MagicMock()
    mock_db.execute = AsyncMock()
    mock_db.commit = AsyncMock()
    mock_db.refresh = AsyncMock()
    mock_db.rollback = AsyncMock()
    mock_db.flush = AsyncMock()

    exec_cycle = MagicMock()
    exec_cycle.scalars.return_value.first.return_value = cycle
    exec_audits = MagicMock()
    exec_audits.scalars.return_value.all.return_value = [techm_audit, sbin_audit]
    mock_db.execute.side_effect = [exec_cycle, exec_audits]

    with (
        patch("backend.services.swing_audit_service.ensure_swing_audit_schema", new=AsyncMock()),
        patch("backend.services.swing_audit_service._get_swing_algo_settings", new=AsyncMock(return_value={"coupled_ratchet_enabled": True, "swing_capital_per_trade": 100000.0})),
        patch("backend.services.swing_audit_service.market_data_service.fetch_quotes_bulk", new=AsyncMock(return_value={"TECHM.NS": {"price": 938.0, "previous_close": 931.65, "open": 930.0}})),
        patch("backend.services.swing_audit_service.market_data_service.fetch_candles", new=AsyncMock(return_value=techm_candles)),
        patch("backend.services.corporate_actions_service.corporate_actions_service.fetch_live_corporate_actions", new=AsyncMock(return_value={"splits": [{"event_type": "BONUS", "ex_date": "2026-11-27", "factor": 0.5}], "restructuring_events": []})),
        patch("backend.services.swing_audit_service.SwingAuditService.generate_excel_workbook", new=AsyncMock(return_value=tmp_path / "cat.xlsx")),
    ):
        res = await SwingAuditService.update_daily_prices(mock_db, cycle_id=cycle.id)

    assert res["updated_count"] >= 1
    assert techm_audit.status == "IN_PROGRESS"
    assert techm_audit.exit_price is None
    assert pytest.approx(float(techm_audit.buy_price), rel=1e-2) == 915.54
    assert "[CA_ADJ:" in (techm_audit.notes or "")

    # Now verify full Excel generation includes Category Wise Performance & Corporate Actions sheets
    mock_db_xl = MagicMock()
    mock_db_xl.commit = AsyncMock()
    exec_cycle_xl = MagicMock()
    exec_cycle_xl.scalars.return_value.first.return_value = cycle
    mock_db_xl.execute = AsyncMock(return_value=exec_cycle_xl)

    with (
        patch("backend.services.swing_audit_service.ensure_swing_audit_schema", new=AsyncMock()),
        patch("backend.services.swing_audit_service.get_audit_dir", return_value=tmp_path),
    ):
        xl_path = await SwingAuditService.generate_excel_workbook(mock_db_xl, cycle.id)

    assert xl_path is not None and xl_path.exists()
    wb = openpyxl.load_workbook(xl_path)
    assert "Corporate Actions & Splits" in wb.sheetnames
    assert "Category Wise Performance" in wb.sheetnames
    ws_cat = wb["Category Wise Performance"]
    cat_texts = [str(cell.value) for row in ws_cat.iter_rows() for cell in row if cell.value is not None]
    assert any("Banking & Financials" in t for t in cat_texts)
    assert any("IT & Technology" in t for t in cat_texts)
    assert any("ALL CATEGORIES TOTAL" in t for t in cat_texts)
    assert any("TECHM" in t for t in cat_texts)
    assert any("SBIN" in t for t in cat_texts)


@pytest.mark.asyncio
async def test_funnel_rejects_extreme_volatility_and_unadjusted_spike_outliers():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine, tables=[Stock.__table__, Candle.__table__])
    sync_factory = sessionmaker(bind=engine, expire_on_commit=False)

    @contextlib.asynccontextmanager
    async def _async_session_factory():
        with sync_factory() as s:
            yield _SyncToAsyncSessionBridge(s)

    end_dt = date.today()
    with sync_factory() as db:
        stocks = [
            Stock(symbol="CLEANBUY.NS", name="Clean Pullback", exchange="NSE", is_active=True, last_close=120.0, delivery_pct=54.0, avg_turnover_cr=22.0, last_bhavcopy_date=end_dt.isoformat()),
            Stock(symbol="PRIZORGLITCH.NS", name="Glitch Spike Co", exchange="NSE", is_active=True, last_close=182.2, delivery_pct=65.0, avg_turnover_cr=18.0, last_bhavcopy_date=end_dt.isoformat()),
        ]
        candles = []
        for i in range(70):
            d = end_dt - timedelta(days=69 - i)
            ts = datetime(d.year, d.month, d.day, 10, 0, tzinfo=timezone.utc)
            c = 98.0 + (i * 0.40 if i < 65 else (65 * 0.40) - (i - 64) * 0.9)
            candles.append(Candle(symbol="CLEANBUY.NS", timeframe="1d", timestamp=ts, open=Decimal(str(round(c, 2))), high=Decimal(str(round(c * 1.02, 2))), low=Decimal(str(round(c * 0.985, 2))), close=Decimal(str(round(c, 2))), volume=350_000))

            # PRIZOR-like series: older high bars (~1350) followed by recent 182.20 bars -> huge ATR & spike
            if i < 55:
                gp = 1280.0
                gh = 1420.0
                gl = 1200.0
            else:
                gp = 182.2
                gh = 260.0 if i < 62 else 186.0
                gl = 178.0
            candles.append(Candle(symbol="PRIZORGLITCH.NS", timeframe="1d", timestamp=ts, open=Decimal(str(gp)), high=Decimal(str(gh)), low=Decimal(str(gl)), close=Decimal(str(gp)), volume=280_000))

        db.add_all(stocks)
        db.add_all(candles)
        db.commit()

    with patch.object(bhav_mod, "AsyncSessionLocal", _async_session_factory):
        shortlisted, _ = await BhavcopyService.run_high_profit_near_best_buy_funnel(limit=50)

    engine.dispose()
    syms = [item["symbol"] for item in shortlisted]
    assert "CLEANBUY.NS" in syms
    assert "PRIZORGLITCH.NS" not in syms


@pytest.mark.asyncio
async def test_screener_sl_target_prevents_atr_inversion_and_vetoes_anomalous_spikes():
    now_dt = datetime.now(timezone.utc)
    # Reproduce PRIZOR: CMP 182.20, raw ATR = 101.08 (55% of CMP), recent spike bar at 1400
    prizor_candles = [
        {
            "timestamp": (now_dt - timedelta(days=70 - i)).isoformat(),
            "open": 182.0 if i >= 58 else 1250.0,
            "high": 1400.0 if i == 56 else (186.0 if i >= 58 else 1320.0),
            "low": 176.0 if i >= 58 else 1180.0,
            "close": 182.20,
            "volume": 250000,
        }
        for i in range(70)
    ]
    # Also test a legitimate high-volatility small cap with ATR = 7% of CMP (> 5.67% crossover!)
    hivol_candles = [
        {
            "timestamp": (now_dt - timedelta(days=70 - i)).isoformat(),
            "open": 100.0,
            "high": 105.0,
            "low": 97.0,
            "close": 100.0,
            "volume": 400000,
        }
        for i in range(70)
    ]

    info_prizor = {"name": "Prizor Viztech Ltd", "roe": 0.36, "revenue_growth": 0.43, "debt_to_equity": 0.2, "pe_ratio": 18.0, "market_cap": 2_000_000_000}
    info_hivol = {"name": "HiVol SmallCap Ltd", "roe": 0.24, "revenue_growth": 0.28, "debt_to_equity": 0.3, "pe_ratio": 20.0, "market_cap": 3_000_000_000}
    sig_bull = [{"composite_rating": 82, "adx": 28.0}]
    ai_bull = {"buy_probability": 0.74, "sell_probability": 0.10, "confidence": 0.78}

    def _mock_scoring(candles, symbol, *_args, **_kwargs):
        if symbol == "PRIZOR.NS":
            ind = {"atr_14": 101.08, "ema_21": 195.0, "ema_9": 184.0, "ema_50": 210.0, "bb": {"middle": 200.0, "upper": 1200.0, "lower": 150.0}, "adx": 28.0, "rsi_14": 54.0}
        else:
            ind = {"atr_14": 7.0, "ema_21": 99.0, "ema_9": 99.5, "ema_50": 95.0, "bb": {"middle": 98.0, "upper": 112.0, "lower": 92.0}, "adx": 28.0, "rsi_14": 55.0}
        return ind, sig_bull, ai_bull

    with (
        patch("backend.services.screener.cache_get", new=AsyncMock(return_value=None)),
        patch("backend.services.screener.cache_set", new=AsyncMock(return_value=True)),
        patch("backend.services.screener.market_data_service.get_stock_info", side_effect=[info_prizor, info_hivol]),
        patch("backend.services.screener.market_data_service.fetch_corporate_events", new=AsyncMock(return_value={})),
        patch("backend.data.ingestion.news_scraper.fetch_stock_news", new=AsyncMock(return_value=[])),
        patch("backend.services.corporate_actions_service.corporate_actions_service.fetch_live_corporate_actions", new=AsyncMock(return_value={"splits": [], "restructuring_events": []})),
        patch("backend.services.screener.ScreenerService._compute_symbol_scoring_sync", side_effect=_mock_scoring),
    ):
        res_prizor = await ScreenerService._analyze_symbol(
            "PRIZOR.NS",
            force_refresh=True,
            prefetched_quote={"symbol": "PRIZOR.NS", "price": 182.20, "previous_close": 180.0},
            prefetched_nifty_indicators={"rsi_14": 55.0},
            prefetched_candles=prizor_candles,
        )
        res_hivol = await ScreenerService._analyze_symbol(
            "HIVOL.NS",
            force_refresh=True,
            prefetched_quote={"symbol": "HIVOL.NS", "price": 100.0, "previous_close": 99.0},
            prefetched_nifty_indicators={"rsi_14": 55.0},
            prefetched_candles=hivol_candles,
        )

    # 1. PRIZOR with 55% ATR and 1400 spike must be vetoed from BUY and all prices bounded realistically
    assert res_prizor["action"] != "BUY"
    tp_p = res_prizor["trade_plan"]
    assert tp_p["risk_pct"] <= 10.0
    assert tp_p["expected_gain_pct"] <= 22.0
    t3_p = next(t for t in tp_p["targets"] if "T3" in t["level"])
    assert t3_p["gain_pct"] <= 30.0

    # 2. Normal 7% ATR Small Cap must remain BUY with SL <= 8.5% (min_risk_dist <= max_risk_dist invariant)
    assert res_hivol["action"] == "BUY"
    tp_h = res_hivol["trade_plan"]
    assert tp_h["risk_pct"] <= 8.55
    assert tp_h["reward_to_risk"] >= 2.0
    assert tp_h["expected_gain_pct"] <= 20.0
    t3_h = next(t for t in tp_h["targets"] if "T3" in t["level"])
    assert t3_h["gain_pct"] <= 28.05
