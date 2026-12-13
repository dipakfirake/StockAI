from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.main import app
from backend.models.market_foundations import OptionIvHistory
from backend.models.paper_trade import PaperTrade
from backend.models.user import User
from backend.core.auth import create_access_token, get_current_user, get_current_user_fast
from backend.services.eval_harness import run_all_evals_suite, run_phase2_eval_suite
from backend.services.paper_trading import paper_trading_service


@pytest.mark.asyncio
async def test_phase2_eval_suite_all_pass():
    res = await run_phase2_eval_suite()
    assert res["total_evals"] == 12
    failed = [r for r in res["results"] if not r["passed"]]
    assert res["evals_passed"] == 12, f"Failed Phase 2 evals: {failed}"

    combined = await run_all_evals_suite()
    assert combined["total_evals"] >= 34
    assert combined["evals_passed"] == combined["total_evals"]


def test_alembic_20261210_0005_lineage():
    ini_path = Path(__file__).resolve().parents[1] / "alembic.ini"
    cfg = Config(str(ini_path))
    cfg.set_main_option("version_path_separator", "os")
    cfg.set_main_option("script_location", str(ini_path.parent / "alembic"))
    cfg.set_main_option("version_locations", str(ini_path.parent / "alembic" / "versions"))
    script = ScriptDirectory.from_config(cfg)
    assert script.get_current_head() == "20261210_0005"
    rev = script.get_revision("20261210_0005")
    assert rev is not None and rev.down_revision == "20261208_0004"


@pytest.mark.asyncio
async def test_sqlite_roundtrip_paper_basket_and_option_iv_history(tmp_path):
    db_file = tmp_path / "phase2_roundtrip.db"
    engine = create_engine(f"sqlite:///{db_file}")
    PaperTrade.__table__.create(engine, checkfirst=True)
    OptionIvHistory.__table__.create(engine, checkfirst=True)
    User.__table__.create(engine, checkfirst=True)

    Session = sessionmaker(bind=engine, expire_on_commit=False)
    sync_db = Session()

    class _AsyncSessionProxy:
        def __init__(self, s):
            self._s = s

        def add(self, obj):
            return self._s.add(obj)

        async def execute(self, *args, **kwargs):
            return self._s.execute(*args, **kwargs)

        async def commit(self):
            return self._s.commit()

        async def flush(self):
            return self._s.flush()

        async def refresh(self, obj):
            return self._s.refresh(obj)

    db = _AsyncSessionProxy(sync_db)
    try:
        user = User(
            id=uuid4(),
            email="fno_tester@example.com",
            hashed_password="x",
            name="FnO Tester",
        )
        sync_db.add(user)
        iv_row = OptionIvHistory(
            symbol="NIFTY.NS",
            trade_date=datetime.now(timezone.utc).date(),
            atm_iv=15.4,
            pcr_oi=1.12,
            skew_25d=2.1,
            term_spread=-0.8,
        )
        sync_db.add(iv_row)
        sync_db.commit()

        with patch(
            "backend.data.ingestion.nse_scraper.nse_scraper.fetch_fno_ban_and_mwpl",
            new=AsyncMock(return_value={"ban_symbols": [], "mwpl_map": {}}),
        ):
            res = await paper_trading_service.place_basket_order(
                db=db,
                user_id=user.id,
                underlying="NIFTY.NS",
                strategy_name="BULL_CALL_SPREAD",
                legs=[
                    {"action": "BUY", "type": "CE", "strike": 24500.0, "price": 180.0, "ratio": 1},
                    {"action": "SELL", "type": "CE", "strike": 24700.0, "price": 90.0, "ratio": 1},
                ],
                lots=1,
                product_type="NRML",
                expiry_date="2026-12-31",
            )
        assert len(res["trades"]) == 2
        assert str(res["basket_id"]).startswith("BASKET-") or len(str(res["basket_id"])) >= 8
        persisted = sync_db.query(PaperTrade).all()
        assert len(persisted) == 2
        assert all(str(t.instrument_type).startswith("OPT") for t in persisted)
        assert all(str(t.basket_id) == str(res["basket_id"]) for t in persisted)
    finally:
        sync_db.close()
        engine.dispose()


@pytest.mark.asyncio
async def test_intraday_partial_50pct_and_time_stop(tmp_path):
    from backend.models.settings import SystemSettings
    db_file = tmp_path / "intraday_partial.db"
    engine = create_engine(f"sqlite:///{db_file}")
    PaperTrade.__table__.create(engine, checkfirst=True)
    User.__table__.create(engine, checkfirst=True)
    SystemSettings.__table__.create(engine, checkfirst=True)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    sync_db = Session()

    class _AsyncSessionProxy:
        def __init__(self, s):
            self._s = s

        def add(self, obj):
            return self._s.add(obj)

        async def execute(self, *args, **kwargs):
            return self._s.execute(*args, **kwargs)

        async def commit(self):
            return self._s.commit()

        async def flush(self):
            return self._s.flush()

        async def refresh(self, obj):
            return self._s.refresh(obj)

    db = _AsyncSessionProxy(sync_db)
    try:
        user = User(id=uuid4(), email="intra@example.com", hashed_password="x", name="Intra")
        sync_db.add(user)
        trade = PaperTrade(
            id=uuid4(),
            user_id=user.id,
            symbol="RELIANCE.NS",
            direction="BUY",
            quantity=10,
            entry_price=1000.0,
            stop_loss=990.0,
            target_1=1020.0,
            target_2=1040.0,
            target_3=1060.0,
            product_type="INTRADAY",
            strategy_name="INTRADAY_50PCT_T1_BE",
            status="OPEN",
            opened_at=datetime.now(timezone.utc) - timedelta(minutes=20),
        )
        sync_db.add(trade)
        sync_db.commit()

        from backend.services.paper_trading import PaperTradingService

        with (
            patch("backend.services.paper_trading.PaperTradingService._deactivate_exit_alerts_if_flat", new=AsyncMock()),
            patch("backend.services.market_data.market_data_service.fetch_quotes_bulk", new=AsyncMock(return_value={"RELIANCE.NS": {"price": 1025.0}})),
            patch("backend.services.market_data.market_data_service.fetch_quote", new=AsyncMock(return_value={"price": 1025.0})),
        ):
            await PaperTradingService.evaluate_open_trades(db)
        sync_db.commit()
        sync_db.refresh(trade)
        assert trade.quantity == 5
        assert float(trade.stop_loss) > 1000.0
        assert trade.ratchet_stage == "BREAKEVEN_LOCKED"
        assert trade.strategy_name == "INTRADAY_RUNNER_ACTIVE"
        assert trade.status == "OPEN"
    finally:
        sync_db.close()
        engine.dispose()


def test_ws_fno_symbol_normalization_and_lru_cap():
    from backend.api.websocket import _normalize_ws_symbol, _strip_equity_suffix
    from backend.services.fyers_stream import MAX_WS_SUBSCRIPTIONS

    assert MAX_WS_SUBSCRIPTIONS <= 80
    assert _strip_equity_suffix("RELIANCE.NS") == "RELIANCE"
    assert _strip_equity_suffix("NIFTY26DEC24500CE") == "NIFTY26DEC24500CE"
    assert _normalize_ws_symbol("NIFTY26DEC24500CE") == "NIFTY26DEC24500CE"
    assert _normalize_ws_symbol("NSE:RELIANCE26DECFUT") == "NSE:RELIANCE26DECFUT"
    assert _normalize_ws_symbol("FINPIPE.NS") == "FINPIPE.NS"


def test_phase2_endpoints_auth_and_contracts():
    client = TestClient(app)

    # Protected endpoints reject unauthenticated callers
    for method, url, kwargs in [
        ("get", "/api/market/options/ban-list", {}),
        ("post", "/api/market/options/payoff", {"json": {}}),
        ("get", "/api/market/options/NIFTY.NS/gex", {}),
        ("post", "/api/paper-trades/basket", {"json": {}}),
    ]:
        r = getattr(client, method)(url, **kwargs)
        assert r.status_code in (401, 403), f"{url} returned {r.status_code}"

    # Authenticated contract verification
    fake_user = User(
        id=uuid4(),
        email="auth_p2@example.com",
        hashed_password="x",
        name="Auth User",
        subscription_tier="PRO",
        is_admin=False,
    )
    app.dependency_overrides[get_current_user] = lambda: fake_user
    app.dependency_overrides[get_current_user_fast] = lambda: fake_user
    token = create_access_token({"sub": str(fake_user.id)})
    headers = {"Authorization": f"Bearer {token}"}
    try:
        with patch(
            "backend.data.ingestion.nse_scraper.nse_scraper.fetch_fno_ban_and_mwpl",
            new=AsyncMock(return_value={"ban_symbols": ["SAIL"], "near_ban_symbols": ["RBLBANK"], "mwpl_map": {"SAIL": 96.2}, "source": "MOCK", "updated_at": "2026-12-13"}),
        ):
            r_ban = client.get("/api/market/options/ban-list", headers=headers)
            assert r_ban.status_code == 200
            assert "SAIL" in r_ban.json()["ban_symbols"]

        r_payoff = client.post(
            "/api/market/options/payoff",
            headers=headers,
            json={
                "symbol": "NIFTY.NS",
                "spot_price": 24500.0,
                "legs": [
                    {"action": "BUY", "type": "CE", "strike": 24500.0, "price": 180.0, "ratio": 1},
                    {"action": "SELL", "type": "CE", "strike": 24700.0, "price": 90.0, "ratio": 1},
                ],
                "days_to_expiry": 7,
                "iv_pct": 15.5,
                "lot_size": 25,
                "lots": 1,
            },
        )
        assert r_payoff.status_code == 200
        body = r_payoff.json()
        assert len(body["points"]) >= 10
        assert body["charges"]["total_inr"] > 0
    finally:
        app.dependency_overrides.clear()
