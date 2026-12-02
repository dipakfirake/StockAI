"""
Module 2 Automated Test Suite:
1. CA Forensic, CFA Valuation, Risk Analyst (VaR/CVaR/COVID Stress) & Security Analyst Panel.
2. Integration with QuantCommittee and ScreenerService (_analyze_symbol).
3. Active Holding "Selling Is Near" Exit Radar across all 5 triggers + /api/alerts/exit-radar + alert_tasks.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from backend.models.paper_trade import PaperTrade
from backend.models.user import User
from backend.services.agents.advisory_panel import AdvisoryPanel
from backend.services.agents.quant_committee import QuantCommittee
from backend.services.exit_radar_service import evaluate_position_exit_proximity


@compiles(PG_UUID, "sqlite")
def _compile_pg_uuid_sqlite(type_, compiler, **kw):
    return "CHAR(36)"


class _AsyncProxy:
    def __init__(self, s: Session):
        self._s = s

    def add(self, obj):
        return self._s.add(obj)

    async def execute(self, stmt, params=None, **kwargs):
        return self._s.execute(stmt, params or {}, **kwargs)

    async def commit(self):
        return self._s.commit()


@contextmanager
def _sqlite_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    for tbl in (User.__table__, PaperTrade.__table__):
        tbl.create(engine, checkfirst=True)
    SessionLocal = sessionmaker(bind=engine, expire_on_commit=False, future=True)
    s = SessionLocal()
    try:
        yield _AsyncProxy(s)
    finally:
        s.close()
        engine.dispose()


def _candles(n: int = 80, base: float = 200.0, slope: float = 0.5):
    dt0 = datetime(2026, 7, 1, 10, 0, tzinfo=timezone.utc)
    return [
        {
            "timestamp": (dt0 + timedelta(days=i)).isoformat(),
            "open": base + i * slope - 0.5,
            "high": base + i * slope + 2.0,
            "low": base + i * slope - 2.0,
            "close": base + i * slope,
            "volume": 250_000,
        }
        for i in range(n)
    ]


def test_advisory_panel_distinguishes_garp_quality_vs_distressed_operator_trap():
    bars = _candles(80, base=200.0, slope=0.4)
    garp_info = {
        "roe": 0.24,
        "roce": 0.21,
        "debt_to_equity": 0.2,
        "current_ratio": 2.0,
        "revenue_growth": 0.18,
        "ebitda": 5_000_000_000.0,
        "pe_ratio": 19.0,
        "forward_pe": 15.5,
    }
    adv_good = AdvisoryPanel.evaluate(
        info=garp_info,
        candles=bars,
        current_price=bars[-1]["close"],
        indicators={"rs_momentum_20d": 0.05},
        hygiene_tradable=True,
        hygiene_veto=None,
        hygiene_metrics={"atr_pct": 0.02, "mad_ratio": 1.1, "median_turnover_cr": 18.0, "circuit_days": 0, "zero_vol_days": 0},
        cap_segment="MID_CAP",
        delivery_pct=56.0,
    )
    assert adv_good["consensus"] == "APPROVED"
    assert adv_good["ca_forensic"]["grade"] in ("A", "A+")
    assert adv_good["cfa_valuation"]["style_tag"] == "UNDERVALUED_GARP"
    assert adv_good["risk_analyst"]["var_95_daily_pct"] < 0
    assert adv_good["risk_analyst"]["covid_inflation_stress_shock_pct"] < -4.0
    assert adv_good["security_analyst"]["verdict"] == "CLEAR"

    toxic_info = {
        "roe": -0.15,
        "roce": -0.08,
        "debt_to_equity": 3.4,
        "current_ratio": 0.65,
        "revenue_growth": -0.20,
        "ebitda": -50_000_000.0,
        "pe_ratio": -12.0,
    }
    adv_bad = AdvisoryPanel.evaluate(
        info=toxic_info,
        candles=bars,
        current_price=bars[-1]["close"],
        indicators={"rs_momentum_20d": -0.10},
        hygiene_tradable=False,
        hygiene_veto="Circuit-locked trap",
        hygiene_metrics={"atr_pct": 0.08, "mad_ratio": 3.8, "median_turnover_cr": 0.3, "circuit_days": 5, "zero_vol_days": 4},
        cap_segment="MICRO_CAP",
        delivery_pct=12.0,
    )
    assert adv_bad["consensus"] == "DO_NOT_ENTER"
    assert adv_bad["ca_forensic"]["verdict"] == "FAIL"
    assert adv_bad["security_analyst"]["verdict"] == "BLOCKED"


def test_quant_committee_includes_professional_advisory():
    bars = _candles(80, base=100.0, slope=0.3)
    res = QuantCommittee.evaluate(
        symbol="TCS.NS",
        candles=bars,
        current_price=bars[-1]["close"],
        indicators={"ema_21": 121.0, "ema_50": 115.0, "atr_14": 2.2, "rsi_14": 56.0, "adx_14": 24.0},
        ai_res={"probabilities": {"buy": 0.58, "hold": 0.27, "sell": 0.15}, "confidence": 0.58},
        fund_score=74.0,
        sentiment_score=65.0,
        tech_raw=72.0,
        info={"roe": 0.35, "roce": 0.42, "debt_to_equity": 0.05, "pe_ratio": 25.0, "forward_pe": 22.0, "revenue_growth": 0.12, "ebitda": 1e11},
    )
    assert "professional_advisory" in res
    assert res["professional_advisory"]["ca_forensic"]["verdict"] == "PASS"


def test_selling_is_near_exit_proximity_all_triggers():
    # 1. Near Target (94% of T2 achieved) -> BOOK_PROFIT_NEAR HIGH
    near_t2 = evaluate_position_exit_proximity(
        symbol="ICICIBANK.NS", direction="BUY", entry_price=1000.0, current_price=1094.0,
        stop_loss=1050.0, target_1=1050.0, target_2=1100.0, target_3=1150.0, ratchet_stage="T2_RATCHET_ACTIVE",
    )
    assert near_t2["signal"] == "BOOK_PROFIT_NEAR"
    assert near_t2["urgency"] == "HIGH"

    # 2. Climax Exhaustion (RSI 79 + >2.5 ATR extension)
    exhaust = evaluate_position_exit_proximity(
        symbol="MARUTI.NS", direction="BUY", entry_price=1000.0, current_price=1045.0,
        stop_loss=980.0, target_2=1100.0, indicators={"rsi_14": 79.0, "ema_21": 1005.0, "atr_14": 12.0},
    )
    assert exhaust["signal"] == "EXHAUSTION_WARNING"
    assert exhaust["urgency"] in ("MEDIUM", "HIGH")

    # 3. Trailing Ratchet SL Cushion (< 0.8%) -> TRAIL_STOP_TIGHT
    tight_sl = evaluate_position_exit_proximity(
        symbol="TCS.NS", direction="BUY", entry_price=1000.0, current_price=1054.0,
        stop_loss=1050.0, target_2=1120.0, ratchet_stage="T2_RATCHET_ACTIVE",
    )
    assert tight_sl["signal"] == "TRAIL_STOP_TIGHT"
    assert tight_sl["urgency"] == "HIGH"

    # 4. Macro Crash Protect
    macro_prot = evaluate_position_exit_proximity(
        symbol="LT.NS", direction="BUY", entry_price=1000.0, current_price=1025.0,
        stop_loss=960.0, target_2=1120.0, macro_crash_lock=True,
    )
    assert macro_prot["signal"] == "MACRO_CRASH_PROTECT"
    assert macro_prot["urgency"] == "HIGH"

    # 5. Clean Uptrend intact -> LOW urgency
    intact = evaluate_position_exit_proximity(
        symbol="HDFCBANK.NS", direction="BUY", entry_price=1000.0, current_price=1030.0,
        stop_loss=960.0, target_1=1060.0, target_2=1120.0,
        indicators={"rsi_14": 58.0, "ema_21": 1020.0, "atr_14": 15.0},
    )
    assert intact["signal"] == "HOLD_TREND_INTACT"
    assert intact["urgency"] == "LOW"


def test_alerts_exit_radar_api_endpoint():
    from backend.main import app
    from backend.api.auth import get_current_user
    from backend.core.database import get_db

    user_id = uuid.uuid4()
    user = User(id=user_id, email="trader@stockai.com", name="Trader", hashed_password="x", is_active=True)

    with _sqlite_db() as db:
        db.add(user)
        db.add(
            PaperTrade(
                user_id=user_id,
                symbol="M&M.NS",
                direction="BUY",
                product_type="DELIVERY",
                quantity=10,
                entry_price=Decimal("1000.0"),
                stop_loss=Decimal("970.0"),
                target_1=Decimal("1050.0"),
                target_2=Decimal("1100.0"),
                target_price=Decimal("1100.0"),
                status="OPEN",
            )
        )
        db._s.commit()

        async def _override_user():
            return user

        async def _override_db():
            yield db

        app.dependency_overrides[get_current_user] = _override_user
        app.dependency_overrides[get_db] = _override_db
        try:
            with patch("backend.services.market_data.market_data_service.fetch_quotes_bulk", new=AsyncMock(return_value={"M&M.NS": {"price": 1094.0}})), \
                 patch("backend.services.market_data.market_data_service.fetch_candles", new=AsyncMock(return_value=_candles(40, 1020.0, 1.8))):
                client = TestClient(app)
                resp = client.get("/api/alerts/exit-radar")
                assert resp.status_code == 200
                data = resp.json()
                assert data["open_count"] == 1
                assert data["selling_near_count"] == 1
                assert data["items"][0]["signal"] == "BOOK_PROFIT_NEAR"
        finally:
            app.dependency_overrides.clear()
