from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import numpy as np
import pytest

from backend.models.swing_audit import SwingTradeAudit, SwingTradeAuditCycle
from backend.services.agents.quant_committee import QuantCommittee
from backend.services.rag_service import FinancialRAGService
from backend.services.screener import SECTOR_UNIVERSES, ScreenerService
from backend.services.swing_audit_service import SwingAuditService


def test_nifty50_universe_has_all_50_unique_stocks():
    n50 = SECTOR_UNIVERSES["NIFTY_50"]
    assert len(n50) == 50
    assert len(set(n50)) == 50
    assert "JSWSTEEL.NS" in n50
    assert "BEL.NS" in n50
    assert len(SECTOR_UNIVERSES) == 11


def test_quant_committee_enforces_chop_range_and_profit_first_floors():
    np.random.seed(7)
    candles = []
    px = 100.0
    for i in range(60):
        px += 0.25
        candles.append({
            "timestamp": f"2026-10-{(i % 28) + 1:02d}T09:15:00Z",
            "open": px - 0.3,
            "high": px + 0.8,
            "low": px - 0.6,
            "close": px,
            "volume": 250000,
        })

    comm = QuantCommittee.evaluate(
        symbol="TEST.NS",
        sector="Banking & Financials",
        cap_segment="LARGE_CAP",
        current_price=px,
        candles=candles,
        indicators={"ema_21": px - 1.0, "ema_50": px - 3.0, "atr_14": 2.0, "adx_14": 24.0, "rsi_14": 58.0, "volume": 250000},
        ai_res={"probabilities": {"buy": 0.56, "sell": 0.22, "hold": 0.22}, "confidence": 0.65},
        tech_raw=76.0,
        fund_score=72.0,
        sentiment_score=65.0,
        info={"marketCap": 50000_0000000},
        nifty_ind={"ema_20": 21000.0, "ema_50": 22000.0, "rsi_14": 40.0},
    )
    assert comm["min_ev_pct_buy"] >= 3.2
    assert comm["min_calibrated_win_prob"] >= 0.58


@pytest.mark.asyncio
async def test_swing_audit_50pct_t1_partial_booking_without_t2_pyramiding():
    cycle = SwingTradeAuditCycle(
        id=uuid.uuid4(),
        cycle_number=10,
        from_date=date(2026, 12, 1),
        to_date=date(2026, 12, 15),
        status="ACTIVE",
    )
    audit = SwingTradeAudit(
        id=uuid.uuid4(),
        cycle_id=cycle.id,
        symbol="INFY.NS",
        company_name="Infosys Ltd",
        sector="IT & Technology",
        recommendation_date=date(2026, 12, 1),
        buy_price=Decimal("100.00"),
        target_price=Decimal("108.00"),
        target_1=Decimal("104.00"),
        target_2=Decimal("108.00"),
        target_3=None,
        stop_loss=Decimal("96.00"),
        dynamic_stop_loss=Decimal("96.00"),
        allocated_capital=Decimal("100000.00"),
        status="IN_PROGRESS",
        ratchet_stage="INITIAL",
        tranche_2_active=False,
    )
    audit.daily_prices = []
    cycle.audits = [audit]

    mock_db = MagicMock()
    mock_db.commit = AsyncMock()
    mock_db.refresh = AsyncMock()
    mock_db.add = MagicMock()

    c_res = MagicMock()
    c_res.scalars.return_value.first.return_value = cycle
    a_res = MagicMock()
    a_res.scalars.return_value.all.return_value = [audit]
    dp_res = MagicMock()
    dp_res.scalars.return_value.all.return_value = []
    mock_db.execute = AsyncMock(side_effect=[c_res, a_res, dp_res])

    candles = [
        {"timestamp": "2026-12-01T09:15:00Z", "open": 100.0, "high": 104.5, "low": 99.5, "close": 103.5},
        {"timestamp": "2026-12-02T09:15:00Z", "open": 102.0, "high": 103.0, "low": 100.5, "close": 101.2},
    ]

    with patch("backend.services.swing_audit_service._get_swing_algo_settings", new_callable=AsyncMock) as mock_cfg, \
         patch("backend.services.market_data.market_data_service.fetch_candles", new_callable=AsyncMock) as mock_fc, \
         patch("backend.services.swing_audit_service.market_data_service.fetch_quotes_bulk", new_callable=AsyncMock, return_value={}), \
         patch("backend.services.swing_audit_service.market_data_service.fetch_quote", new_callable=AsyncMock, return_value=None), \
         patch("backend.services.swing_audit_service.SwingAuditService.generate_excel_workbook", new_callable=AsyncMock):
        mock_cfg.return_value = {
            "enable_coupled_ratchet": True,
            "enable_t2_pyramiding": False,
            "swing_atr_multiplier": 1.5,
            "swing_capital_per_trade": 100000.0,
        }
        mock_fc.return_value = candles
        await SwingAuditService.update_daily_prices(mock_db, cycle_id=cycle.id)

    assert audit.status == "STOPPED_IN_PROFIT"
    assert audit.tranche_2_active is False
    # 50% booked at T1 (104.00 => +4.0%) + 50% runner stopped at SL (101.00 => +1.0%) => +2.50% (+₹2,500)
    assert float(audit.profit_loss_pct) >= 2.50
    assert float(audit.realized_pnl_rupees) >= 2500.0
    assert "50% booked at T1" in (audit.notes or "")


def test_rag_chat_directional_fall_rise_and_sideways_verdicts():
    svc = FinancialRAGService()
    bear = svc.generate_deterministic_response(
        "STOCK_ANALYSIS",
        "XYZ.NS",
        {
            "symbol": "XYZ.NS",
            "cmp": 500.0,
            "action": "SELL",
            "total_score": 30.0,
            "swing_forecast": {
                "direction_verdict": "BEARISH_FALL",
                "expected_fall_pct": 7.2,
                "downside_target": 464.0,
                "expected_rise_pct": 1.5,
                "upside_target": 507.5,
            },
            "trade_plan": {"best_buy_price": 464.0, "stop_loss": 515.0, "target_2": 464.0, "expected_gain_pct": 7.2, "risk_pct": 3.0, "reward_to_risk": 2.4},
            "support": 464.0,
            "resistance": 515.0,
        },
        "Analyze XYZ",
    )
    assert "BEARISH_FALL" in bear
    assert "-7.2%" in bear
    assert "464.00" in bear
    assert "Best Buy:" not in bear

    sideways = svc.generate_deterministic_response(
        "STOCK_ANALYSIS",
        "ABC.NS",
        {
            "symbol": "ABC.NS",
            "cmp": 200.0,
            "action": "HOLD",
            "total_score": 58.0,
            "swing_forecast": {
                "direction_verdict": "SIDEWAYS_NO_SWING",
                "expected_fall_pct": 2.0,
                "downside_target": 196.0,
                "expected_rise_pct": 2.5,
                "upside_target": 205.0,
            },
            "trade_plan": {"best_buy_price": 196.0, "stop_loss": 194.0, "target_2": 205.0, "expected_gain_pct": 2.5, "risk_pct": 2.0, "reward_to_risk": 1.25},
            "support": 196.0,
            "resistance": 205.0,
        },
        "Will ABC move?",
    )
    assert "SIDEWAYS_NO_SWING" in sideways
    assert "Won't move cleanly" in sideways
    assert "+2.5%" in sideways
    assert "-2.0%" in sideways
