"""
Phase 1 Comprehensive Evals, Persistence, Schema Migration & Endpoint Security Suite.

Covers:
  - Phase 1 Eval Harness Execution (EVAL-11..EVAL-22) & Combined All-Phases Scorecard
  - Alembic Head Verification (`20261208_0004`)
  - SQLite persistence round-trip for all 7 Phase 1 tables (`StockDeliveryDaily`, `FuturesDailyBar`,
    `MarketBreadthDaily`, `FiiDiiDaily`, `CorporateEventRecord`, `OptionIvHistory`, `FnoLotMaster`),
    delivery z-score & futures DB context helpers, plus Workbook Macro Regime Attribution
  - ScreenerService Phase 1 hard gates (`earnings_blackout`, `ASM Stage II`/`T2T`, `LAGGING` sector
    RRG exclusion, 4-state dynamic score threshold & 1% risk-normalized sizing)
  - Fyers Live Option Chain JSON parser + rate governor integration + `-15`/`401` failover
  - Phase 1 Endpoint Auth Guards (`401`/`403`) & Authenticated Contract Verification
"""

from __future__ import annotations

import contextlib
import json
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.core.database import Base
from backend.main import app
from backend.models.candle import Candle
from backend.models.market_foundations import (
    CorporateEventRecord,
    FiiDiiDaily,
    FnoLotMaster,
    FuturesDailyBar,
    MarketBreadthDaily,
    OptionIvHistory,
    StockDeliveryDaily,
)
from backend.models.stock import Stock
from backend.models.swing_audit import SwingTradeAudit, SwingTradeAuditCycle, SwingTradeAuditPrice
from backend.services.eval_harness import _make_synthetic_ohlcv, run_all_evals_suite, run_phase1_eval_suite


class _SyncToAsyncSessionBridge:
    def __init__(self, sync_session):
        self._s = sync_session

    async def execute(self, *args, **kwargs):
        return self._s.execute(*args, **kwargs)

    def add(self, instance):
        self._s.add(instance)

    def add_all(self, instances):
        self._s.add_all(instances)

    async def flush(self):
        self._s.flush()

    async def commit(self):
        self._s.commit()

    async def rollback(self):
        self._s.rollback()

    def get_bind(self):
        return self._s.get_bind()


@contextlib.asynccontextmanager
async def _memory_async_session_factory():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    sqlite_tables = [
        Stock.__table__,
        Candle.__table__,
        StockDeliveryDaily.__table__,
        FuturesDailyBar.__table__,
        MarketBreadthDaily.__table__,
        FiiDiiDaily.__table__,
        CorporateEventRecord.__table__,
        OptionIvHistory.__table__,
        FnoLotMaster.__table__,
        SwingTradeAuditCycle.__table__,
        SwingTradeAudit.__table__,
        SwingTradeAuditPrice.__table__,
    ]
    Base.metadata.create_all(engine, tables=sqlite_tables)
    SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        with SessionLocal() as sess:
            yield _SyncToAsyncSessionBridge(sess), SessionLocal
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_eval_harness_phase1_and_combined_evals_pass():
    report = await run_phase1_eval_suite()
    failed = [r for r in report["results"] if not r["passed"]]
    assert report["suite"] == "PHASE_1_CORE_EVALS"
    assert report["total_evals"] == 12
    assert report["evals_passed"] == 12, f"Phase 1 Evals failed: {json.dumps(failed, indent=2)}"

    combined = await run_all_evals_suite()
    assert combined["total_evals"] >= 22
    assert combined["evals_passed"] == combined["total_evals"]


def test_alembic_head_matches_phase1_foundation():
    ini_path = Path("backend/alembic.ini")
    if not ini_path.exists():
        ini_path = Path(__file__).resolve().parents[1] / "alembic.ini"
    cfg = Config(str(ini_path))
    alembic_dir = ini_path.parent / "alembic"
    cfg.set_main_option("script_location", str(alembic_dir))
    cfg.set_main_option("version_locations", str(alembic_dir / "versions"))
    script = ScriptDirectory.from_config(cfg)
    revs = [rev.revision for rev in script.walk_revisions()]
    assert "20261208_0004" in revs
    assert script.get_current_head() == "20261210_0005"


@pytest.mark.asyncio
async def test_phase1_sqlite_models_ingestion_and_workbook_regime_sheet(tmp_path, monkeypatch):
    from backend.data.ingestion.bhavcopy_service import BhavcopyService
    from backend.services.swing_audit_service import SwingAuditService

    monkeypatch.setenv("AUDIT_DIR", str(tmp_path))

    fo_csv = (
        "INSTRUMENT,SYMBOL,EXPIRY_DT,STRIKE_PR,OPTION_TYP,OPEN,HIGH,LOW,CLOSE,SETTLE_PR,CONTRACTS,VAL_INLAKH,OPEN_INT,CHG_IN_OI,TIMESTAMP\n"
        "FUTSTK,RELIANCE,31-Dec-2026,0,XX,1340,1365,1335,1360,1360,25000,68000,8000000,450000,08-DEC-2026\n"
        "FUTIDX,NIFTY,31-Dec-2026,0,XX,24500,24650,24480,24610,24610,120000,2953200,15000000,500000,08-DEC-2026\n"
    )

    async with _memory_async_session_factory() as (db, sync_factory):
        trade_dt = date(2026, 12, 8)
        fo_stats = await BhavcopyService.ingest_fo_day(db, trade_dt, csv_text=fo_csv)
        assert fo_stats["futures_upserted"] == 2

        fut_rows = (await db.execute(select(FuturesDailyBar))).scalars().all()
        assert len(fut_rows) == 2

        # Populate delivery series for Z-score check across 6 days (spike on day 6)
        db.add(Stock(symbol="RELIANCE.NS", name="Reliance Industries", exchange="NSE", is_active=True, last_close=1360.0))
        for i in range(6):
            d_i = trade_dt - timedelta(days=5 - i)
            db.add(
                StockDeliveryDaily(
                    symbol="RELIANCE.NS",
                    trade_date=d_i,
                    delivery_qty=100000 + (i * 5000),
                    delivery_pct=42.0 if i < 5 else 78.0,
                    delivery_value_rs=(100_000_000.0 + i * 5_000_000.0) if i < 5 else 450_000_000.0,
                )
            )
        db.add(MarketBreadthDaily(trade_date=trade_dt, universe="ALL_NSE", advances=310, declines=180, pct_above_50ema=62.5))
        db.add(FiiDiiDaily(trade_date=trade_dt, fii_cash_net=Decimal("1450.0"), dii_cash_net=Decimal("900.0")))
        db.add(CorporateEventRecord(symbol="RELIANCE.NS", event_type="BOARD_MEETING", event_date=date(2026, 12, 10), title="Q3 Results Board Meeting"))
        db.add(OptionIvHistory(symbol="NIFTY.NS", trade_date=trade_dt, atm_iv=14.2, pcr_oi=1.12))
        db.add(FnoLotMaster(symbol="RELIANCE", underlying="RELIANCE", instrument_type="FUTSTK", lot_size=500, exchange="NSE", effective_month="2026-12"))
        await db.commit()

        @contextlib.asynccontextmanager
        async def _patch_session():
            with sync_factory() as s2:
                yield _SyncToAsyncSessionBridge(s2)

        with patch("backend.data.ingestion.bhavcopy_service.AsyncSessionLocal", _patch_session):
            z_map = await BhavcopyService.get_delivery_zscore_map(db, ["RELIANCE.NS"])
            f_ctx = await BhavcopyService.get_futures_db_context(db, ["RELIANCE.NS", "NIFTY.NS"])

        assert float((z_map.get("RELIANCE.NS") or {}).get("delivery_value_z") or 0.0) > 1.0
        assert "RELIANCE.NS" in f_ctx and f_ctx["RELIANCE.NS"]["near_oi"] > 0

        # Verify Excel workbook includes Category Wise Performance + Macro Regime attribution section
        cycle = SwingTradeAuditCycle(
            id=uuid.uuid4(),
            cycle_number=99,
            from_date=date(2026, 12, 1),
            to_date=date(2026, 12, 11),
            status="ACTIVE",
        )
        db.add(cycle)
        await db.flush()
        db.add(
            SwingTradeAudit(
                cycle_id=cycle.id,
                symbol="RELIANCE.NS",
                sector="Energy",
                macro_regime="BULL_TREND",
                recommendation_date=date(2026, 12, 2),
                buy_price=Decimal("1340"),
                stop_loss=Decimal("1290"),
                target_price=Decimal("1460"),
                status="TARGET_ACHIEVED",
                exit_date=date(2026, 12, 6),
                exit_price=Decimal("1460"),
                profit_loss_pct=Decimal("8.96"),
                realized_pnl_rupees=Decimal("8960"),
                total_score=Decimal("84"),
            )
        )
        await db.commit()

        wb_path = await SwingAuditService.generate_excel_workbook(db, cycle.id)
        assert wb_path is not None and wb_path.exists()
        import openpyxl
        wb = openpyxl.load_workbook(wb_path, data_only=False)
        assert "Category Wise Performance" in wb.sheetnames
        cat_text = " ".join(
            str(cell.value)
            for row in wb["Category Wise Performance"].iter_rows()
            for cell in row
            if cell.value is not None
        )
        assert "Macro Regime Win Rate Attribution (Phase 1)" in cat_text
        assert "BULL_TREND" in cat_text


@pytest.mark.asyncio
async def test_screener_phase1_vetoes_and_risk_normalized_sizing():
    from backend.services.screener import ScreenerService

    bars = _make_synthetic_ohlcv(160, 1000.0, 0.004)
    fake_quote = {"price": float(bars[-1]["close"]), "change_pct": 1.6, "volume": 2500000}

    base_ctx = {
        "regime_info": {
            "quant_regime": "BULL_TREND",
            "legacy_regime": "CALM",
            "min_buy_score": 60.0,
            "min_ev_floor": 0.5,
            "min_rr_floor": 1.4,
            "position_size_mult": 1.0,
            "prefer_pullback": False,
            "crash_lock_active": False,
        },
        "global_macro": {"inr_stress_active": False, "yield_shock_active": False, "global_risk_off": False},
        "sector_rrg": {},
        "delivery_meta": {"delivery_value_z": 1.8},
    }

    fake_ai = {
        "action": "BUY",
        "score": 82.0,
        "confidence": 0.85,
        "calibrated_win_prob": 0.68,
        "expected_value_pct": 3.5,
        "signal_reasons": ["Strong momentum"],
        "trade_plan": {
            "entry_price": float(bars[-1]["close"]),
            "best_buy_price": float(bars[-1]["close"]) * 0.99,
            "stop_loss": float(bars[-1]["close"]) * 0.94,
            "target_price": float(bars[-1]["close"]) * 1.12,
            "target_1": float(bars[-1]["close"]) * 1.06,
            "target_2": float(bars[-1]["close"]) * 1.12,
            "expected_gain_pct": 12.0,
            "risk_pct": 5.0,
            "reward_to_risk": 2.4,
            "estimated_hold_time": "10 Days",
        },
    }

    nifty_ind_clean = {"close": 25000.0, "ema_20": 24700.0, "ema_50": 24300.0, "_phase1_ctx": base_ctx}

    with patch("backend.services.screener.cache_get", new_callable=AsyncMock, return_value=None), \
         patch("backend.services.screener.cache_set", new_callable=AsyncMock), \
         patch("backend.services.screener.market_data_service.fetch_quote", new_callable=AsyncMock, return_value=fake_quote), \
         patch("backend.services.screener.market_data_service.fetch_candles", new_callable=AsyncMock, return_value=bars), \
         patch("backend.services.screener.market_data_service.get_stock_info", new_callable=AsyncMock, return_value={"sector": "IT", "pe_ratio": 22.0, "roe": 0.22}), \
         patch("backend.services.screener.market_data_service.fetch_corporate_events", new_callable=AsyncMock, return_value={"splits": []}), \
         patch("backend.data.ingestion.news_scraper.fetch_stock_news", new_callable=AsyncMock, return_value=[]), \
         patch("backend.services.corporate_actions_service.corporate_actions_service.fetch_live_corporate_actions", new_callable=AsyncMock, return_value={"splits": [], "restructuring_events": [], "news_events": []}), \
         patch("backend.services.corporate_actions_service.corporate_actions_service.check_earnings_blackout", return_value={"in_blackout": False, "earnings_date": None, "trading_days_until": None, "reason": None}), \
         patch("backend.services.screener.ai_engine_service.score", return_value=fake_ai):
        res_clean = await ScreenerService._analyze_symbol("TESTSYM.NS", force_refresh=True, prefetched_quote=fake_quote, prefetched_candles=bars, prefetched_nifty_indicators=nifty_ind_clean)

        assert res_clean.get("macro_regime") == "BULL_TREND"
        assert float(res_clean.get("risk_normalized_capital_inr") or 0.0) > 0.0

        # 1. Pre-earnings blackout veto blocks fresh BUY -> HOLD
        with patch("backend.services.corporate_actions_service.corporate_actions_service.check_earnings_blackout",
                   return_value={"in_blackout": True, "earnings_date": "2026-12-09", "trading_days_until": 1, "reason": "Earnings blackout guard"}):
            res_blk = await ScreenerService._analyze_symbol("TESTBLK.NS", force_refresh=True, prefetched_quote=fake_quote, prefetched_candles=bars, prefetched_nifty_indicators=nifty_ind_clean)
            assert res_blk["action"] == "HOLD"

    # 2. ASM Stage II surveillance blocks BUY -> HOLD
    surv_ctx = dict(base_ctx)
    surv_ctx["delivery_meta"] = {"surveillance_stage": "STAGE_II", "is_t2t": True}
    nifty_ind_surv = {"close": 25000.0, "ema_20": 24700.0, "ema_50": 24300.0, "_phase1_ctx": surv_ctx}
    with patch("backend.services.screener.cache_get", new_callable=AsyncMock, return_value=None), \
         patch("backend.services.screener.cache_set", new_callable=AsyncMock), \
         patch("backend.services.screener.market_data_service.fetch_quote", new_callable=AsyncMock, return_value=fake_quote), \
         patch("backend.services.screener.market_data_service.fetch_candles", new_callable=AsyncMock, return_value=bars), \
         patch("backend.services.screener.market_data_service.get_stock_info", new_callable=AsyncMock, return_value={"sector": "IT", "pe_ratio": 22.0, "roe": 0.22}), \
         patch("backend.services.screener.market_data_service.fetch_corporate_events", new_callable=AsyncMock, return_value={"splits": []}), \
         patch("backend.data.ingestion.news_scraper.fetch_stock_news", new_callable=AsyncMock, return_value=[]), \
         patch("backend.services.corporate_actions_service.corporate_actions_service.fetch_live_corporate_actions", new_callable=AsyncMock, return_value={"splits": [], "restructuring_events": [], "news_events": []}), \
         patch("backend.services.corporate_actions_service.corporate_actions_service.check_earnings_blackout", return_value={"in_blackout": False, "earnings_date": None, "trading_days_until": None, "reason": None}), \
         patch("backend.services.screener.ai_engine_service.score", return_value=fake_ai):
        res_asm = await ScreenerService._analyze_symbol("TESTASM.NS", force_refresh=True, prefetched_quote=fake_quote, prefetched_candles=bars, prefetched_nifty_indicators=nifty_ind_surv)
        assert res_asm["action"] == "HOLD"

    # 3. LAGGING sector RRG blocks fresh BUY -> HOLD
    lag_ctx = dict(base_ctx)
    lag_ctx["sector_rrg"] = {"^CNXIT": {"quadrant": "LAGGING", "above_ema20": False, "sector_gate_pass": False}}
    nifty_ind_lag = {"close": 25000.0, "ema_20": 24700.0, "ema_50": 24300.0, "_phase1_ctx": lag_ctx}
    with patch("backend.services.screener.cache_get", new_callable=AsyncMock, return_value=None), \
         patch("backend.services.screener.cache_set", new_callable=AsyncMock), \
         patch("backend.services.screener.market_data_service.fetch_quote", new_callable=AsyncMock, return_value=fake_quote), \
         patch("backend.services.screener.market_data_service.fetch_candles", new_callable=AsyncMock, return_value=bars), \
         patch("backend.services.screener.market_data_service.get_stock_info", new_callable=AsyncMock, return_value={"sector": "IT", "pe_ratio": 22.0, "roe": 0.22}), \
         patch("backend.services.screener.market_data_service.fetch_corporate_events", new_callable=AsyncMock, return_value={"splits": []}), \
         patch("backend.data.ingestion.news_scraper.fetch_stock_news", new_callable=AsyncMock, return_value=[]), \
         patch("backend.services.corporate_actions_service.corporate_actions_service.fetch_live_corporate_actions", new_callable=AsyncMock, return_value={"splits": [], "restructuring_events": [], "news_events": []}), \
         patch("backend.services.corporate_actions_service.corporate_actions_service.check_earnings_blackout", return_value={"in_blackout": False, "earnings_date": None, "trading_days_until": None, "reason": None}), \
         patch("backend.services.screener.ai_engine_service.score", return_value=fake_ai):
        res_lag = await ScreenerService._analyze_symbol("TESTLAG.NS", force_refresh=True, prefetched_quote=fake_quote, prefetched_candles=bars, prefetched_nifty_indicators=nifty_ind_lag)
        assert res_lag["action"] == "HOLD"


@pytest.mark.asyncio
async def test_fyers_live_option_chain_http_parser_and_auth_failover():
    from backend.services.market_data import MarketDataService
    from backend.services.options_chain_feeder import _fetch_fyers_option_chain

    sample_json = {
        "s": "ok",
        "data": {
            "expiryData": [{"date": "31-12-2026"}],
            "optionsChain": [
                {"option_type": "", "strike_price": -1, "ltp": 25020.0},
                {"option_type": "CE", "strike_price": 24950.0, "ltp": 230.0, "oi": 900000, "oich": 20000, "iv": 14.0},
                {"option_type": "PE", "strike_price": 24950.0, "ltp": 140.0, "oi": 1550000, "oich": 75000, "iv": 14.3},
                {"option_type": "CE", "strike_price": 25000.0, "ltp": 185.0, "oi": 1200000, "oich": 50000, "iv": 13.8},
                {"option_type": "PE", "strike_price": 25000.0, "ltp": 165.0, "oi": 1450000, "oich": 80000, "iv": 14.2},
                {"option_type": "CE", "strike_price": 25050.0, "ltp": 145.0, "oi": 1600000, "oich": 90000, "iv": 13.7},
                {"option_type": "PE", "strike_price": 25050.0, "ltp": 195.0, "oi": 1100000, "oich": 30000, "iv": 14.4},
            ],
        },
    }

    fake_resp = MagicMock(status_code=200)
    fake_resp.json.return_value = sample_json
    fake_client = AsyncMock()
    fake_client.get = AsyncMock(return_value=fake_resp)
    fake_ctx = AsyncMock()
    fake_ctx.__aenter__.return_value = fake_client

    fake_fyers = SimpleNamespace(client_id="APP123", token="TOK999")

    MarketDataService._fyers_token_valid = True
    MarketDataService._fyers_cooldown_until = 0.0
    with patch("backend.services.market_data.MarketDataService.check_and_record_fyers_rate_budget", new_callable=AsyncMock, return_value=True), \
         patch("backend.services.market_data.market_data_service._get_fyers_client", new_callable=AsyncMock, return_value=fake_fyers), \
         patch("httpx.AsyncClient", return_value=fake_ctx):
        res = await _fetch_fyers_option_chain("NIFTY.NS", 25000.0, 14.0)

    assert res is not None
    assert res["is_simulated_chain"] is False
    assert res["chain_source"] == "Fyers Live Option Chain"
    assert res["pcr"] > 1.0
    assert res["lot_size"] == 75
    assert len(res["chain"]) == 3

    # Auth rejection -15 marks token invalid gracefully and returns None
    bad_resp = MagicMock(status_code=200)
    bad_resp.json.return_value = {"s": "error", "code": -15, "message": "Invalid token"}
    fake_client.get = AsyncMock(return_value=bad_resp)
    with patch("backend.services.market_data.MarketDataService.check_and_record_fyers_rate_budget", new_callable=AsyncMock, return_value=True), \
         patch("backend.services.market_data.market_data_service._get_fyers_client", new_callable=AsyncMock, return_value=fake_fyers), \
         patch("httpx.AsyncClient", return_value=fake_ctx), \
         patch("backend.services.market_data.MarketDataService.mark_fyers_token_expired") as mock_mark:
        bad = await _fetch_fyers_option_chain("NIFTY.NS", 25000.0, 14.0)
        assert bad is None
        mock_mark.assert_called_once()


def test_phase1_endpoints_auth_and_contracts():
    from backend.core.auth import get_current_user, require_pro_tier
    from backend.core.database import get_db

    client = TestClient(app)

    protected = [
        "/api/market/sectors/rrg",
        "/api/market/sectors",
        "/api/market/breadth",
        "/api/market/fii-dii",
        "/api/market/regime",
        "/api/market/india-intelligence",
        "/api/market/options/NIFTY",
        "/api/market/futures/RELIANCE",
        "/api/scanner/futures",
        "/api/scanner/options",
    ]
    for path in protected:
        r = client.get(path)
        assert r.status_code in (401, 403), f"Expected 401/403 on unauth GET {path}, got {r.status_code}"

    fake_user = SimpleNamespace(id="u-p1", email="p1@test.com", subscription_tier="PRO", is_admin=False)
    fake_db = AsyncMock()
    app.dependency_overrides[get_current_user] = lambda: fake_user
    app.dependency_overrides[require_pro_tier] = lambda: fake_user
    app.dependency_overrides[get_db] = lambda: fake_db
    try:
        bars_bench = _make_synthetic_ohlcv(110, 24000.0, 0.0005)
        bars_sec = _make_synthetic_ohlcv(110, 35000.0, 0.004)

        # 1. /api/market/sectors/rrg & /api/market/sectors (11 indices + quadrant)
        with patch("backend.api.market.cache_get", new_callable=AsyncMock, return_value=None), \
             patch("backend.api.market.cache_set", new_callable=AsyncMock), \
             patch("backend.api.market.market_data_service.fetch_candles", new_callable=AsyncMock,
                   side_effect=lambda sym, *a, **kw: bars_bench if sym == "^NSEI" else bars_sec):
            r_rrg = client.get("/api/market/sectors/rrg")
            assert r_rrg.status_code == 200
            j_rrg = r_rrg.json()
            assert j_rrg.get("benchmark") == "^NSEI"
            assert j_rrg.get("count") == 11
            assert len(j_rrg.get("sectors", [])) == 11
            assert "quadrant" in j_rrg["sectors"][0]

        with patch("backend.api.market.cache_get", new_callable=AsyncMock,
                   side_effect=lambda k: {"sectors": j_rrg["sectors"]} if "rrg" in k else None), \
             patch("backend.api.market.cache_set", new_callable=AsyncMock), \
             patch("backend.api.market.market_data_service.fetch_quotes_bulk", new_callable=AsyncMock,
                   return_value={s["symbol"]: {"price": 25000.0, "change": 100.0, "change_pct": 0.4} for s in j_rrg["sectors"]}):
            r_sec = client.get("/api/market/sectors")
            assert r_sec.status_code == 200
            j_sec = r_sec.json()
            assert len(j_sec.get("sectors", [])) == 11
            assert "rrg_quadrant" in j_sec["sectors"][0]

        # 2. /api/market/regime (4-state quant_regime + crash_lock_active)
        bars_regime = _make_synthetic_ohlcv(250, 24000.0, 0.001)
        with patch("backend.api.market.cache_get", new_callable=AsyncMock, return_value=None), \
             patch("backend.api.market.cache_set", new_callable=AsyncMock), \
             patch("backend.api.market.market_data_service.fetch_candles", new_callable=AsyncMock, return_value=bars_regime):
            r_reg = client.get("/api/market/regime")
            assert r_reg.status_code == 200
            j_reg = r_reg.json()
            assert j_reg.get("quant_regime") in ("BULL_TREND", "CHOP_RANGE", "HIGH_VOL_EXPANSION", "BEAR_DISTRIBUTION")
            assert "crash_lock_active" in j_reg

        # 3. /api/market/breadth (EMA ladder + McClellan + distribution days)
        with patch("backend.api.market.cache_get", new_callable=AsyncMock, return_value=None), \
             patch("backend.api.market.cache_set", new_callable=AsyncMock), \
             patch("backend.api.market.market_data_service.fetch_quotes_bulk", new_callable=AsyncMock,
                   return_value={"RELIANCE.NS": {"price": 1350.0, "change": 12.0}, "TCS.NS": {"price": 3800.0, "change": -20.0}}), \
             patch("backend.api.market.compute_real_pct_above_200ema", new_callable=AsyncMock, return_value=60.0), \
             patch("backend.data.ingestion.bhavcopy_service.bhavcopy_service.prefetch_local_daily_candles",
                   new_callable=AsyncMock, return_value={"^NSEI": bars_regime, "RELIANCE.NS": bars_regime, "TCS.NS": bars_regime}):
            r_br = client.get("/api/market/breadth")
            assert r_br.status_code == 200
            j_br = r_br.json()
            assert "pct_above_200ema" in j_br
            assert "mcclellan_oscillator" in j_br
            assert "distribution_days_25d" in j_br

        # 4. /api/market/fii-dii (DB fallback honesty labeling when live NSE fails)
        engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(engine, tables=[FiiDiiDaily.__table__])
        SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)
        with SessionLocal() as sess:
            sess.add(FiiDiiDaily(trade_date=date(2026, 12, 8), fii_cash_net=Decimal("1250.0"), dii_cash_net=Decimal("850.0")))
            sess.commit()

        @contextlib.asynccontextmanager
        async def _patch_fii_db():
            with SessionLocal() as sess:
                yield _SyncToAsyncSessionBridge(sess)

        try:
            with patch("backend.api.market.nse_scraper.fetch_fii_dii_flows", new_callable=AsyncMock, return_value=None), \
                 patch("backend.core.database.AsyncSessionLocal", _patch_fii_db):
                r_fii = client.get("/api/market/fii-dii")
                assert r_fii.status_code == 200
                j_fii = r_fii.json().get("fii_dii") or {}
                assert j_fii.get("is_fallback") is True
                assert float(j_fii.get("fii_net") or 0.0) == 1250.0
        finally:
            engine.dispose()

        # 5. /api/market/options/NIFTY (modeled honesty + lot size 75)
        with patch("backend.api.market.cache_get", new_callable=AsyncMock, return_value=None), \
             patch("backend.api.market.cache_set", new_callable=AsyncMock), \
             patch("backend.api.market.market_data_service.fetch_quote", new_callable=AsyncMock,
                   side_effect=lambda sym: {"price": 14.5} if sym == "^INDIAVIX" else {"price": 25000.0, "change_pct": 0.4}), \
             patch("backend.services.options_chain_feeder._fetch_fyers_option_chain", new_callable=AsyncMock, return_value=None), \
             patch("backend.services.options_chain_feeder._fetch_nse_option_chain", new_callable=AsyncMock, return_value=None):
            r_opt = client.get("/api/market/options/NIFTY")
            assert r_opt.status_code == 200
            j_opt = r_opt.json()
            assert j_opt.get("is_simulated_chain") is True
            assert j_opt.get("lot_size") == 75
            assert isinstance(j_opt.get("chain"), list) and len(j_opt["chain"]) > 0

        # 6. /api/market/futures/RELIANCE (T-Bill spread, basis regime, rollover signal, lot 500)
        bars_rel = _make_synthetic_ohlcv(100, 1300.0, 0.003)
        with patch("backend.api.market.cache_get", new_callable=AsyncMock, return_value=None), \
             patch("backend.api.market.cache_set", new_callable=AsyncMock), \
             patch("backend.api.market.market_data_service.fetch_quote", new_callable=AsyncMock,
                   side_effect=lambda sym: {"price": 15.0} if sym == "^INDIAVIX" else {"price": 1350.0, "change_pct": 1.1}), \
             patch("backend.api.market.market_data_service.fetch_candles", new_callable=AsyncMock, return_value=bars_rel), \
             patch("backend.data.ingestion.bhavcopy_service.bhavcopy_service.get_futures_db_context", new_callable=AsyncMock,
                   return_value={"RELIANCE.NS": {"near_oi": 8000000, "next_oi": 1800000, "oi_change_pct": 5.0, "oi_3d_pct": 7.5, "oi_5d_pct": 9.0, "oi_intensity_ratio": 1.4, "rollover_spread": 8.5, "near_close": 1360.0}}):
            r_fut = client.get("/api/market/futures/RELIANCE")
            assert r_fut.status_code == 200
            j_fut = r_fut.json()
            assert j_fut.get("lot_size") == 500
            cm = j_fut.get("contract_metrics") or {}
            assert "cost_of_carry_vs_tbill_pct" in cm
            assert "basis_regime" in cm
            assert "rollover_signal" in cm
            assert "oi_intensity_ratio" in cm

        # 7. /api/market/india-intelligence, /api/scanner/futures & /api/scanner/options
        with patch("backend.api.market.india_intelligence.get_comprehensive_regime", new_callable=AsyncMock,
                   return_value={"regime": "BULL_TREND", "confidence": 0.78, "breadth": {"pct_above_50ema": 64.0}}):
            r_ii = client.get("/api/market/india-intelligence")
            assert r_ii.status_code == 200
            assert r_ii.json().get("regime") == "BULL_TREND"

        bars_scan = _make_synthetic_ohlcv(100, 1500.0, 0.002)
        with patch("backend.core.cache.cache_get", new_callable=AsyncMock, return_value=None), \
             patch("backend.core.cache.cache_set", new_callable=AsyncMock), \
             patch("backend.data.ingestion.bhavcopy_service.bhavcopy_service.prefetch_local_daily_candles",
                   new_callable=AsyncMock, return_value={}), \
             patch("backend.data.ingestion.bhavcopy_service.bhavcopy_service.get_futures_db_context",
                   new_callable=AsyncMock, return_value={}), \
             patch("backend.api.scanner.market_data_service.fetch_quotes_bulk", new_callable=AsyncMock,
                   return_value={"^INDIAVIX": {"price": 14.5}, "RELIANCE.NS": {"price": 1500.0, "change_pct": 0.8}, "TCS.NS": {"price": 3800.0, "change_pct": 0.5}}), \
             patch("backend.api.scanner.market_data_service.fetch_candles", new_callable=AsyncMock, return_value=bars_scan):
            r_sf = client.get("/api/scanner/futures?limit=2")
            assert r_sf.status_code == 200
            assert isinstance(r_sf.json().get("items"), list)

            with patch("backend.services.options_chain_feeder._fetch_fyers_option_chain", new_callable=AsyncMock, return_value=None), \
                 patch("backend.services.options_chain_feeder._fetch_nse_option_chain", new_callable=AsyncMock, return_value=None):
                r_so = client.get("/api/scanner/options?limit=2")
                assert r_so.status_code == 200
                assert isinstance(r_so.json().get("items"), list)

    finally:
        app.dependency_overrides.clear()
