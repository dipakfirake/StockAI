from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.data.ingestion import bhavcopy_service as bhav_mod
from backend.data.ingestion.bhavcopy_service import BhavcopyService
from backend.models.candle import Candle
from backend.models.stock import Base, Stock
from backend.services.regime_engine import SCREENER_TO_SECTOR_INDEX
from backend.services.screener import (
    MAX_BUY_SHORTLIST,
    SECTOR_DISPLAY_NAMES,
    SECTOR_UNIVERSES,
    ScreenerService,
)


def test_sector_index_mapping_matches_display_names():
    assert SCREENER_TO_SECTOR_INDEX[SECTOR_DISPLAY_NAMES["AUTO"]] == "^CNXAUTO"
    assert SCREENER_TO_SECTOR_INDEX[SECTOR_DISPLAY_NAMES["ENERGY"]] == "^CNXENERGY"
    assert SCREENER_TO_SECTOR_INDEX["Auto & EV"] == "^CNXAUTO"
    assert SCREENER_TO_SECTOR_INDEX["Energy & Power"] == "^CNXENERGY"


def test_expanded_sector_universes_keep_11_keys_and_no_duplicates():
    assert len(SECTOR_UNIVERSES) == 11
    assert MAX_BUY_SHORTLIST == 5
    for key, syms in SECTOR_UNIVERSES.items():
        assert len(syms) == len(set(syms)), f"Duplicate tickers found in {key}"
        if key == "NIFTY_50":
            assert len(syms) == 50
        else:
            assert len(syms) >= 20, f"Sector {key} should have >=20 canonical liquid stocks, got {len(syms)}"
        for sym in syms:
            assert sym.endswith(".NS"), f"Expected .NS ticker in {key}, got {sym}"
            assert sym not in ("TATAMOTORS.NS", "LTIM.NS"), f"Legacy ticker {sym} in {key}"


@pytest.mark.asyncio
async def test_sector_scan_uses_local_funnel_and_caps_buys_at_top_5():
    base_bars = [
        {
            "timestamp": (datetime.now(timezone.utc) - timedelta(days=65 - j)).isoformat(),
            "open": 100.0 + j * 0.25,
            "high": 102.0 + j * 0.25,
            "low": 99.0 + j * 0.25,
            "close": 101.0 + j * 0.25,
            "volume": 250000,
        }
        for j in range(65)
    ]
    shortlisted = [
        {"symbol": f"BK{i:02d}.NS", "funnel_score": 90.0 - i, "delivery_pct": 50.0, "avg_turnover_cr": 40.0}
        for i in range(10)
    ]
    candles_map = {s["symbol"]: list(base_bars) for s in shortlisted}
    quotes = {s["symbol"]: {"symbol": s["symbol"], "price": 120.0, "change_pct": 0.8} for s in shortlisted}

    async def _fake_funnel(*args, **kwargs):
        assert kwargs.get("sector_filter") == "BANKING"
        meta = kwargs.get("meta_out")
        if isinstance(meta, dict):
            meta.update({
                "sector_universe_total": 148,
                "passed_liquidity": 62,
                "scored_count": 58,
                "shortlisted_count": len(shortlisted),
                "source": "bhavcopy_local_db",
            })
        return shortlisted, candles_map

    async def _fake_analyze(sym, *args, **kwargs):
        idx = int(sym[2:4])
        if idx < 8:
            # 8 qualifying BUY setups; screener must keep only Top 5 ranked by profit quality
            ev = 2.6 + (idx * 0.4)  # Higher idx = higher EV -> BK07..BK03 should win
            return {
                "symbol": sym,
                "name": sym,
                "sector": "Banking & Financials",
                "cap_segment": "LARGE_CAP",
                "action": "BUY",
                "buy_veto_reason": None,
                "total_score": 78.0 + idx,
                "expected_value_pct": ev,
                "calibrated_win_prob": 0.56 + (idx * 0.01),
                "high_profit_rank_score": 75.0 + idx * 2.0,
                "chartist": {"chartist_score_delta": 2.0},
                "indicators": {"ema_50": 110.0},
                "trade_plan": {
                    "current_price": 120.0,
                    "best_buy_price": 119.0,
                    "stop_loss": 115.0,
                    "target_price": 130.0,
                    "expected_gain_pct": 9.2,
                    "reward_to_risk": 2.75,
                    "expected_value_pct": ev,
                    "calibrated_win_prob": 0.56 + (idx * 0.01),
                },
            }
        reason = "Chartist bearish reversal veto" if idx == 8 else "Sector Index Gate (Nifty Bank LAGGING) -> HOLD."
        return {
            "symbol": sym,
            "name": sym,
            "sector": "Banking & Financials",
            "cap_segment": "LARGE_CAP",
            "action": "HOLD",
            "buy_veto_reason": reason,
            "total_score": 66.0,
            "indicators": {"ema_50": 110.0},
            "trade_plan": {
                "current_price": 120.0,
                "best_buy_price": 114.0,
                "stop_loss": 110.0,
                "target_price": 126.0,
                "entry_advice": f"Precision Veto -> HOLD: {reason}",
            },
        }

    with (
        patch("backend.services.screener.cache_get", new=AsyncMock(return_value=None)),
        patch("backend.services.screener.cache_set", new=AsyncMock(return_value=True)),
        patch(
            "backend.data.ingestion.bhavcopy_service.bhavcopy_service.run_local_vectorized_funnel",
            new=AsyncMock(side_effect=_fake_funnel),
        ) as funnel_mock,
        patch(
            "backend.services.screener.market_data_service.fetch_quotes_bulk",
            new=AsyncMock(return_value=quotes),
        ) as bulk_mock,
        patch(
            "backend.services.screener.market_data_service.fetch_candles",
            new=AsyncMock(return_value=base_bars),
        ),
        patch(
            "backend.services.screener.indicator_service.compute_all",
            return_value={"close": 25500.0, "ema_21": 25200.0, "ema_50": 24900.0, "adx_14": 25.0},
        ),
        patch.object(ScreenerService, "_analyze_symbol", side_effect=_fake_analyze),
    ):
        res = await ScreenerService.run_screener(sector="BANKING", force_refresh=True)

    assert funnel_mock.await_count == 1
    assert bulk_mock.await_count == 1
    assert res["summary"]["sector_universe_total"] == 148
    assert res["summary"]["stage2_shortlisted"] == 10
    assert res["summary"]["raw_buy_candidates"] == 8
    assert res["summary"]["buy_shortlist_cap"] == 5
    assert res["summary"]["buy_count"] == 5
    assert len(res["buy_stocks"]) == 5
    # Highest-EV setups ranked first
    assert [s["symbol"] for s in res["buy_stocks"]] == ["BK07.NS", "BK06.NS", "BK05.NS", "BK04.NS", "BK03.NS"]
    assert res["summary"]["veto_breakdown"]["CHARTIST"] == 1
    assert res["summary"]["veto_breakdown"]["SECTOR_RRG"] == 1
    assert res["macro_regime"] == res["summary"]["macro_regime"]


@pytest.mark.asyncio
async def test_local_vectorized_funnel_filters_sector_db_rows_without_api_calls():
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine, tables=[Stock.__table__, Candle.__table__])
    sync_sess = sessionmaker(bind=engine, future=True)

    class _AsyncWrap:
        def __init__(self, s):
            self._s = s

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            self._s.close()

        async def execute(self, stmt):
            return self._s.execute(stmt)

    end_dt = date.today()
    with sync_sess() as db:
        rows = [
            Stock(symbol="FINA.NS", name="Fin A", exchange="NSE", sector="Financial Services", industry="Private Sector Bank", last_close=500.0, delivery_pct=52.0, avg_turnover_cr=80.0, is_active=True),
            Stock(symbol="FINB.NS", name="Fin B", exchange="NSE", sector="Banking", industry="NBFC Lending", last_close=320.0, delivery_pct=48.0, avg_turnover_cr=45.0, is_active=True),
            Stock(symbol="PHRM.NS", name="Pharma X", exchange="NSE", sector="Healthcare", industry="Pharmaceuticals", last_close=900.0, delivery_pct=55.0, avg_turnover_cr=90.0, is_active=True),
            Stock(symbol="PENNYBK.NS", name="Penny Bank", exchange="NSE", sector="Banking", industry="Bank", last_close=8.0, delivery_pct=20.0, avg_turnover_cr=0.4, is_active=True),
        ]
        db.add_all(rows)
        candles = []
        for sym, start_p in (("FINA.NS", 420.0), ("FINB.NS", 270.0), ("PHRM.NS", 800.0)):
            for i in range(70):
                dt = datetime.combine(end_dt - timedelta(days=70 - i), datetime.min.time(), tzinfo=timezone.utc)
                p = start_p + i * 1.1
                candles.append(Candle(symbol=sym, timeframe="1d", timestamp=dt, open=p - 1.0, high=p + 2.0, low=p - 2.0, close=p, volume=300000))
        db.add_all(candles)
        db.commit()

    meta: dict = {}
    with patch.object(bhav_mod, "AsyncSessionLocal", lambda: _AsyncWrap(sync_sess())):
        shortlisted, c_map = await BhavcopyService.run_local_vectorized_funnel(
            limit=30,
            mode="HIGH_PROFIT_NEAR_BEST_BUY",
            sector_filter="BANKING",
            seed_symbols=["SEEDBANK.NS"],
            meta_out=meta,
        )
    engine.dispose()

    syms = {x["symbol"] for x in shortlisted}
    assert syms == {"FINA.NS", "FINB.NS"}
    assert "PHRM.NS" not in syms
    assert "PENNYBK.NS" not in syms
    assert meta["sector_universe_total"] >= 3
    assert meta["passed_liquidity"] == 2
    assert set(c_map.keys()) == {"FINA.NS", "FINB.NS"}

