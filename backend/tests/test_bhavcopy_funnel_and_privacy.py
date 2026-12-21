from __future__ import annotations

import asyncio
import contextlib
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from backend.core.database import Base
from backend.data.ingestion import bhavcopy_service as bhav_mod
from backend.data.ingestion.bhavcopy_service import (
    BhavcopyService,
    compute_split_adjustment_factor,
    parse_bse_udiff_csv,
    parse_nse_delivery_csv,
    parse_nse_udiff_csv,
)
from backend.data.ingestion.news_scraper import fetch_stock_news
from backend.models.candle import Candle
from backend.models.stock import Stock
from backend.services.rag_service import rag_service
from backend.services.screener import ScreenerService


def _make_daily_series(
    symbol: str,
    days: int,
    start_price: float,
    step: float,
    base_volume: int,
    end_date: date,
) -> list[Candle]:
    bars: list[Candle] = []
    price = start_price
    for i in range(days):
        d = end_date - timedelta(days=(days - 1 - i))
        ts = datetime(d.year, d.month, d.day, 10, 0, 0, tzinfo=timezone.utc)
        price = max(1.0, price + step)
        vol = int(base_volume * (2.2 if i == days - 1 else 1.0))
        bars.append(
            Candle(
                symbol=symbol,
                timeframe="1d",
                timestamp=ts,
                open=Decimal(str(round(price * 0.99, 4))),
                high=Decimal(str(round(price * 1.02, 4))),
                low=Decimal(str(round(price * 0.98, 4))),
                close=Decimal(str(round(price, 4))),
                volume=vol,
            )
        )
    return bars


@pytest.mark.asyncio
async def test_nse_and_bse_udiff_parsing_and_isin_dedup():
    trade_dt = date(2026, 12, 1)

    sec_csv = (
        "SYMBOL, SERIES, DATE1, PREV_CLOSE, OPEN_PRICE, HIGH_PRICE, LOW_PRICE, LAST_PRICE, CLOSE_PRICE, AVG_PRICE, TTL_TRD_QNTY, TURNOVER_LACS, NO_OF_TRADES, DELIV_QTY, DELIV_PER\n"
        "RELIANCE, EQ, 01-Dec-2026, 1360.00, 1365.00, 1375.00, 1358.00, 1369.00, 1369.10, 1368.00, 8000000, 109440.00, 120000, 4200000, 52.50\n"
        "TESTSM, SM, 01-Dec-2026, 100.00, 101.00, 102.00, 99.00, 101.50, 101.50, 101.00, 50000, 50.50, 200, 40000, 80.00\n"
        "BOND1, N1, 01-Dec-2026, 1000.00, 1000.00, 1000.00, 1000.00, 1000.00, 1000.00, 1000.00, 100, 1.00, 5, 100, 100.00\n"
    )
    deliv = parse_nse_delivery_csv(sec_csv)
    assert deliv == {"RELIANCE": 52.5, "TESTSM": 80.0}

    nse_csv = (
        "TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,XpryDt,FininstrmActlXpryDt,StrkPric,OptnTp,FinInstrmNm,OpnPric,HghPric,LwPric,ClsPric,LastPric,PrvsClsgPric,UndrlygPric,SttlmPric,OpnIntrst,ChngInOpnIntrst,TtlTradgVol,TtlTrfVal,TtlNbOfTxsExctd,SsnId,NewBrdLotQty,Rmks,Rsvd1,Rsvd2,Rsvd3,Rsvd4\n"
        "2026-12-01,2026-12-01,CM,NSE,STK,2885,INE002A01018,RELIANCE,EQ,,,,,Reliance Industries Limited,1365.00,1375.00,1358.00,1369.10,1369.00,1360.00,,,,0,8000000,10944000000.00,120000,,,,,,\n"
        "2026-12-01,2026-12-01,CM,NSE,DEB,9999,INE999N01011,NCDTRASH,N1,,,,,Non Convertible Debenture,1000.00,1000.00,1000.00,1000.00,1000.00,1000.00,,,,0,100,100000.00,5,,,,,,\n"
    )
    nse_map = parse_nse_udiff_csv(nse_csv, trade_dt, deliv_map=deliv)
    assert list(nse_map.keys()) == ["INE002A01018"]
    assert nse_map["INE002A01018"].symbol == "RELIANCE.NS"
    assert nse_map["INE002A01018"].delivery_pct == 52.5

    bse_csv = (
        "TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,XpryDt,FininstrmActlXpryDt,StrkPric,OptnTp,FinInstrmNm,OpnPric,HghPric,LwPric,ClsPric,LastPric,PrvsClsgPric,UndrlygPric,SttlmPric,OpnIntrst,ChngInOpnIntrst,TtlTradgVol,TtlTrfVal,TtlNbOfTxsExctd,SsnId,NewBrdLotQty,Rmks,Rsvd1,Rsvd2,Rsvd3,Rsvd4\n"
        "2026-12-01,2026-12-01,CM,BSE,STK,500325,INE002A01018,RELIANCE,A,,,,,RELIANCE INDUSTRIES LTD,1366.00,1376.00,1359.00,1370.00,1370.00,1361.00,,,,0,500000,685000000.00,10000,,,,,,\n"
        "2026-12-01,2026-12-01,CM,BSE,STK,500012,INE146B01015,ANDHRAPET,B,,,,,ANDHRA PETROCHEMICALS,34.10,35.20,33.90,34.64,34.64,34.00,,,,0,250000,8660000.00,900,,,,,,\n"
        "2026-12-01,2026-12-01,CM,BSE,STK,500999,INE888Z01019,ZTRASH,Z,,,,,SUSPENDED CO,12.00,12.00,12.00,12.00,12.00,12.00,,,,0,1000,12000.00,5,,,,,,\n"
        "2026-12-01,2026-12-01,CM,BSE,G,900001,IN0020200001,GOISECG,F,,,,,GOVT SECURITY,100.00,100.00,100.00,100.00,100.00,100.00,,,,0,100,10000.00,1,,,,,,\n"
    )
    bse_only, isin_to_scrip = parse_bse_udiff_csv(bse_csv, trade_dt, existing_nse_isins=nse_map)
    assert len(bse_only) == 1
    assert bse_only[0].symbol == "ANDHRAPET.BO"
    assert bse_only[0].bse_scrip_code == "500012"
    assert isin_to_scrip["INE002A01018"] == "500325"


def test_split_adjustment_factor_detection():
    # Normal daily/circuit moves and small dividends must NOT trigger split rescaling
    assert compute_split_adjustment_factor(1000.0, 1005.0) is None
    assert compute_split_adjustment_factor(1000.0, 820.0) is None
    assert compute_split_adjustment_factor(1000.0, 1200.0) is None
    # True corporate splits / bonuses (>=25% drop or >=85% reverse split) trigger rescaling
    assert pytest.approx(compute_split_adjustment_factor(1000.0, 200.0), rel=1e-4) == 0.2
    assert pytest.approx(compute_split_adjustment_factor(500.0, 250.0), rel=1e-4) == 0.5
    assert pytest.approx(compute_split_adjustment_factor(100.0, 200.0), rel=1e-4) == 2.0
    assert compute_split_adjustment_factor(0.0, 100.0) is None


class _SyncToAsyncSessionBridge:
    """Thin AsyncSession adapter over stdlib SQLite Session for dependency-free DB tests."""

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


@pytest.mark.asyncio
async def test_ingest_day_corporate_split_continuity_and_funnel_speed():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine, tables=[Stock.__table__, Candle.__table__])
    sync_factory = sessionmaker(bind=engine, expire_on_commit=False)

    @contextlib.asynccontextmanager
    async def _async_session_factory():
        with sync_factory() as s:
            yield _SyncToAsyncSessionBridge(s)

    d1 = date(2026, 11, 27)
    d2 = date(2026, 11, 30)

    rec_day1 = [
        bhav_mod.BhavcopyEquityRecord(
            symbol="SPLITCO.NS",
            name="Split Test Co",
            exchange="NSE",
            isin="INE111A01011",
            series="EQ",
            bse_scrip_code="500111",
            trade_date=d1,
            open=990.0,
            high=1010.0,
            low=985.0,
            close=1000.0,
            prev_close=995.0,
            volume=100_000,
            turnover_rs=100_000_000.0,
            delivery_pct=55.0,
        )
    ]
    # 1:5 split announced overnight: exchange reports PrvsClsgPric=200.0 vs prior stored close=1000.0
    rec_day2 = [
        bhav_mod.BhavcopyEquityRecord(
            symbol="SPLITCO.NS",
            name="Split Test Co",
            exchange="NSE",
            isin="INE111A01011",
            series="EQ",
            bse_scrip_code="500111",
            trade_date=d2,
            open=202.0,
            high=210.0,
            low=199.0,
            close=208.0,
            prev_close=200.0,
            volume=650_000,
            turnover_rs=135_200_000.0,
            delivery_pct=60.0,
        )
    ]

    async with _async_session_factory() as db:
        r1 = await BhavcopyService.ingest_day(db, d1, records=rec_day1)
        assert r1["candles_upserted"] == 1
        assert r1["splits_adjusted"] == 0

        r2 = await BhavcopyService.ingest_day(db, d2, records=rec_day2)
        assert r2["candles_upserted"] == 1
        assert r2["splits_adjusted"] == 1

        candles = (
            await db.execute(
                select(Candle).where(Candle.symbol == "SPLITCO.NS").order_by(Candle.timestamp)
            )
        ).scalars().all()
        assert len(candles) == 2
        # Day 1 bar should now be scaled cleanly by 0.2x price and 5x volume
        assert pytest.approx(float(candles[0].close), rel=1e-3) == 200.0
        assert candles[0].volume == 500_000
        assert pytest.approx(float(candles[1].close), rel=1e-3) == 208.0

        # Out-of-order older historical backfill must NOT overwrite newer Stock snapshot metadata
        d0 = date(2026, 11, 20)
        rec_older = [
            bhav_mod.BhavcopyEquityRecord(
                symbol="SPLITCO.NS",
                name="Split Test Co",
                exchange="NSE",
                isin="INE111A01011",
                series="EQ",
                bse_scrip_code="500111",
                trade_date=d0,
                open=945.0,
                high=960.0,
                low=940.0,
                close=950.0,
                prev_close=948.0,
                volume=90_000,
                turnover_rs=85_500_000.0,
                delivery_pct=42.0,
            )
        ]
        await BhavcopyService.ingest_day(db, d0, records=rec_older)
        stock_row = (await db.execute(select(Stock).where(Stock.symbol == "SPLITCO.NS"))).scalar_one()
        assert stock_row.last_bhavcopy_date == d2.isoformat()
        assert pytest.approx(float(stock_row.last_close), rel=1e-3) == 208.0

    # Seed 1,500 liquid & illiquid equities (65 daily bars each) to benchmark Stage 1-2 funnel
    end_dt = date.today()
    async with _async_session_factory() as db:
        bulk_stocks = []
        bulk_candles = []
        for idx in range(1500):
            sym = f"STK{idx:04d}.NS" if idx % 3 != 0 else f"BSTK{idx:04d}.BO"
            # Give every 10th stock sub-threshold price/turnover to ensure SQL filter drops them
            is_penny = idx % 10 == 0
            last_p = 11.5 if is_penny else 120.0 + (idx % 200)
            turnover = 0.4 if is_penny else 5.0 + (idx % 50)
            bulk_stocks.append(
                Stock(
                    symbol=sym,
                    name=f"Stock {idx}",
                    exchange="BSE" if sym.endswith(".BO") else "NSE",
                    is_active=True,
                    last_close=last_p,
                    delivery_pct=48.0 if idx % 2 == 0 else 28.0,
                    avg_turnover_cr=turnover,
                    last_bhavcopy_date=end_dt.isoformat(),
                )
            )
            if not is_penny:
                bulk_candles.extend(
                    _make_daily_series(
                        sym,
                        days=65,
                        start_price=last_p * 0.85,
                        step=(last_p * 0.15) / 65.0,
                        base_volume=100_000 + (idx % 50) * 5_000,
                        end_date=end_dt,
                    )
                )
        db.add_all(bulk_stocks)
        db.add_all(bulk_candles)
        await db.commit()

    with patch.object(bhav_mod, "AsyncSessionLocal", _async_session_factory):
        t0 = time.perf_counter()
        shortlisted, candles_by_sym = await BhavcopyService.run_local_vectorized_funnel(limit=45)
        elapsed = time.perf_counter() - t0

    engine.dispose()

    assert len(shortlisted) == 45
    assert len(candles_by_sym) == 45
    assert elapsed < 5.0
    for item in shortlisted:
        # Penny stocks excluded cleanly at SQL Stage 1
        assert not item["symbol"].startswith(("STK0000", "BSTK0000", "STK0010", "BSTK0030"))
        assert len(candles_by_sym[item["symbol"]]) == 65


@pytest.mark.asyncio
async def test_all_liquid_india_screener_uses_single_bulk_quote_and_zero_candle_fetches():
    shortlisted = [
        {
            "symbol": f"WIN{i:02d}.NS",
            "funnel_score": 88.0 - i,
            "rsi_14": 58.0,
            "vol_ratio": 1.8,
            "delivery_pct": 52.0,
            "avg_turnover_cr": 25.0,
            "exchange": "NSE",
        }
        for i in range(12)
    ]
    base_bars = [
        {
            "timestamp": (datetime.now(timezone.utc) - timedelta(days=70 - j)).isoformat(),
            "open": 100.0 + j * 0.2,
            "high": 102.0 + j * 0.2,
            "low": 99.0 + j * 0.2,
            "close": 101.0 + j * 0.2,
            "volume": 200000,
        }
        for j in range(65)
    ]
    candles_map = {item["symbol"]: list(base_bars) for item in shortlisted}
    bulk_quotes = {
        item["symbol"]: {
            "symbol": item["symbol"],
            "price": 115.0,
            "change": 1.2,
            "change_percent": 1.05,
            "volume": 310000,
        }
        for item in shortlisted
    }

    fetch_candles_calls = []

    async def _spy_fetch_candles(sym: str, timeframe: str = "1d", limit: int = 200, *args, **kwargs):
        fetch_candles_calls.append(sym)
        return list(base_bars)

    async def _fake_analyze(
        sym: str,
        force_refresh: bool = False,
        prefetched_quote=None,
        prefetched_nifty_indicators=None,
        prefetched_candles=None,
    ):
        assert prefetched_candles is not None and len(prefetched_candles) == 65
        assert prefetched_quote is not None and prefetched_quote["price"] == 115.0
        return {
            "symbol": sym,
            "action": "BUY",
            "total_score": 78,
            "price": prefetched_quote["price"],
            "trade_plan": {"expected_gain_pct": 7.5, "reward_to_risk": 2.4},
        }

    with (
        patch("backend.services.screener.cache_get", new=AsyncMock(return_value=None)),
        patch("backend.services.screener.cache_set", new=AsyncMock(return_value=True)),
        patch(
            "backend.data.ingestion.bhavcopy_service.bhavcopy_service.run_local_vectorized_funnel",
            new=AsyncMock(return_value=(shortlisted, candles_map)),
        ),
        patch(
            "backend.services.screener.market_data_service.fetch_quotes_bulk",
            new=AsyncMock(return_value=bulk_quotes),
        ) as bulk_mock,
        patch(
            "backend.services.screener.market_data_service.fetch_candles",
            side_effect=_spy_fetch_candles,
        ),
        patch.object(ScreenerService, "_analyze_symbol", side_effect=_fake_analyze),
        patch("backend.services.groq_service.groq_service.generate_completion", new=AsyncMock()) as groq_mock,
    ):
        res = await ScreenerService.run_screener(
            symbols=None,
            sector="ALL_LIQUID_INDIA",
            force_refresh=True,
        )

    assert bulk_mock.await_count == 1
    equity_bulk_syms = [s for s in bulk_mock.await_args.args[0] if s != "^INDIAVIX"]
    assert len(equity_bulk_syms) == 12
    # Only benchmark indices (`^NSEI`, `^INDIAVIX`) may call fetch_candles; 0 per-stock candle calls!
    assert all(s in ("^NSEI", "^INDIAVIX") for s in fetch_candles_calls)
    assert groq_mock.await_count == 0
    assert res["total_scanned"] == 12
    assert res["summary"]["raw_buy_candidates"] == 12
    assert res["summary"]["buy_shortlist_cap"] == 5
    assert len(res["buy_stocks"]) == 5
    assert res["buy_stocks"][0]["delivery_pct"] == 52.0


@pytest.mark.asyncio
async def test_screener_start_scan_job_handles_all_liquid_india_without_typeerror():
    with (
        patch("backend.services.screener.cache_get", new=AsyncMock(return_value=None)),
        patch("backend.services.screener.cache_set", new=AsyncMock(return_value=True)),
        patch.object(ScreenerService, "_execute_claimed_scan_job", new=AsyncMock(return_value={"total_scanned": 45})),
    ):
        job = await ScreenerService.start_scan_job(sector="ALL_LIQUID_INDIA", force_refresh=True)
        await asyncio.sleep(0)

    assert job["sector"] == "ALL_LIQUID_INDIA"
    assert job["total"] == 45


@pytest.mark.asyncio
async def test_outbound_api_privacy_zero_internal_branding_or_weights():
    captured_headers = {}

    class _FakeResp:
        status_code = 200
        text = "<rss><channel></channel></rss>"

    class _FakeAsyncClient:
        def __init__(self, headers=None, **kwargs):
            captured_headers.update(headers or {})

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url):
            return _FakeResp()

    with (
        patch("backend.data.ingestion.news_scraper.cache_get", new=AsyncMock(return_value=None)),
        patch("backend.data.ingestion.news_scraper.cache_set", new=AsyncMock(return_value=True)),
        patch("backend.data.ingestion.news_scraper.httpx.AsyncClient", _FakeAsyncClient),
    ):
        await fetch_stock_news("TCS.NS")

    ua = captured_headers.get("User-Agent", "")
    assert "StockAI" not in ua
    assert "Mozilla/5.0" in ua

    raw_context = {
        "symbol": "INFY.NS",
        "cmp": 1520.0,
        "action": "BUY",
        "total_score": 84,
        "is_fast_growth": True,
        "cap_segment": "LARGE_CAP",
        "entry_type": "BREAKOUT",
        "platform": "StockAI",
        "support": 1480.0,
        "resistance": 1580.0,
        "news_sentiment": "POSITIVE",
        "trade_plan": {
            "best_buy_price": 1515.0,
            "stop_loss": 1465.0,
            "target_1": 1585.0,
            "target_2": 1640.0,
            "expected_gain_pct": 4.6,
            "risk_pct": 3.3,
            "reward_to_risk": 2.1,
            "hold_time": "2-4 Weeks",
        },
    }
    sanitized = rag_service._sanitize_context_for_external_llm("STOCK_ANALYSIS", raw_context)
    serialized = str(sanitized)
    for forbidden in ("StockAI", "STOCKAI", "total_score", "is_fast_growth", "cap_segment", "entry_type", "LARGE_CAP", "BREAKOUT"):
        assert forbidden not in serialized
    assert sanitized["cmp"] == 1520.0
    assert sanitized["bias"] == "bullish"
    assert sanitized["levels"]["stop_loss"] == 1465.0


def test_celery_live_broker_transport_safe_for_brpop_and_inspect_ping(monkeypatch):
    import importlib
    import backend.celery_app as ca

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    try:
        reloaded = importlib.reload(ca)
        opts = reloaded.celery_app.conf.broker_transport_options
        assert float(opts["socket_timeout"]) >= 10.0
        assert "sep" not in opts
        assert opts["priority_steps"] == [0, 3, 6, 9]
        assert reloaded.celery_app.conf.broker_connection_retry_on_startup is True
    finally:
        monkeypatch.setenv("PYTEST_CURRENT_TEST", "restore")
        importlib.reload(ca)
