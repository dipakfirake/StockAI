"""
Regression & Integration Suite for Closed-Loop Self-Learning & Auto-Recovery Engine.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.api.admin import require_admin
from backend.core.auth import create_access_token, get_current_user
from backend.main import app
from backend.models.swing_audit import SwingTradeAudit, SwingTradeAuditCycle, SwingTradeAuditPrice
from backend.models.user import User
from backend.services.ml import auto_learning_service as als
from backend.services.ml import queue_b_optimizer as qbo
from backend.services.ml.model_registry import ModelRegistry


class _SyncProxy:
    def __init__(self, s):
        self._s = s

    async def execute(self, stmt):
        return self._s.execute(stmt)

    async def commit(self):
        self._s.commit()

    async def flush(self):
        self._s.flush()

    async def refresh(self, obj):
        self._s.refresh(obj)

    def add(self, obj):
        self._s.add(obj)

    async def rollback(self):
        self._s.rollback()


def _sqlite_audit_db():
    engine = create_engine("sqlite:///:memory:", future=True)
    for tbl in (
        SwingTradeAuditCycle.__table__,
        SwingTradeAudit.__table__,
        SwingTradeAuditPrice.__table__,
    ):
        tbl.create(engine, checkfirst=True)
    Sess = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    sync_s = Sess()
    return engine, sync_s, _SyncProxy(sync_s)


def _seed_matured_trades(sync_s, cycle_id, specs):
    for i, (sym, sec, st, pct, pnl) in enumerate(specs):
        sync_s.add(
            SwingTradeAudit(
                id=uuid.uuid4(),
                cycle_id=cycle_id,
                symbol=sym,
                company_name=sym,
                sector=sec,
                recommendation_date=date(2026, 11, 20) + timedelta(days=i % 10),
                exit_date=date(2026, 12, 1) + timedelta(days=i % 10),
                buy_price=Decimal("100.00"),
                target_price=Decimal("110.00"),
                stop_loss=Decimal("95.00"),
                allocated_capital=Decimal("100000.00"),
                status=st,
                profit_loss_pct=Decimal(str(pct)),
                realized_pnl_rupees=Decimal(str(pnl)),
                fill_confirmed=True,
            )
        )
    sync_s.commit()


def test_queue_b_mtime_cross_process_hot_reload(tmp_path, monkeypatch):
    qb_file = tmp_path / "queue_b_params.json"
    monkeypatch.setattr(qbo, "QUEUE_B_PARAMS_PATH", str(qb_file))
    monkeypatch.setattr(qbo, "_cached_params", None)
    monkeypatch.setattr(qbo, "_cached_mtime", None)

    qbo.save_queue_b_params({"min_ev_pct_buy": 1.5, "sector_multipliers": {"IT": 1.05}})
    first = qbo.load_queue_b_params()
    assert first["min_ev_pct_buy"] == 1.5

    # Simulate another container writing updated Queue B params on disk
    time.sleep(0.02)
    payload = {**first, "min_ev_pct_buy": 2.4, "recovery_mode": "DEFENSIVE_RECOVERY"}
    qb_file.write_text(json.dumps(payload), encoding="utf-8")
    os.utime(qb_file, (time.time() + 2, time.time() + 2))

    reloaded = qbo.load_queue_b_params()
    assert reloaded["min_ev_pct_buy"] == 2.4
    assert reloaded["recovery_mode"] == "DEFENSIVE_RECOVERY"


@pytest.mark.asyncio
async def test_bayesian_autotune_respects_floor_bounds_and_cooldowns(tmp_path, monkeypatch):
    qb_file = tmp_path / "queue_b_params.json"
    state_file = tmp_path / "auto_learning_state.json"
    monkeypatch.setattr(qbo, "QUEUE_B_PARAMS_PATH", str(qb_file))
    monkeypatch.setattr(qbo, "_cached_params", None)
    monkeypatch.setattr(qbo, "_cached_mtime", None)

    engine, sync_s, db = _sqlite_audit_db()
    try:
        cyc = SwingTradeAuditCycle(
            id=uuid.uuid4(),
            cycle_number=1,
            from_date=date(2026, 11, 11),
            to_date=date(2026, 11, 26),
            status="COMPLETED",
        )
        sync_s.add(cyc)
        sync_s.flush()

        # Fewer than 15 matured trades -> skips safely
        _seed_matured_trades(sync_s, cyc.id, [
            ("TCS.NS", "IT & Technology", "TARGET_1_ACHIEVED", 6.0, 6000.0),
            ("INFY.NS", "IT & Technology", "STOPPED_IN_PROFIT", 4.0, 4000.0),
        ])
        res_skip = await als.run_bayesian_queue_b_autotune(db, min_matured_samples=15, state_path=state_file)
        assert res_skip["status"] == "insufficient_samples"

        # Seed 13 more matured trades in Cycle 1 + repeated SL on LOSSCO.NS in Cycle 2
        cyc2 = SwingTradeAuditCycle(
            id=uuid.uuid4(),
            cycle_number=2,
            from_date=date(2026, 11, 27),
            to_date=date(2026, 12, 11),
            status="COMPLETED",
        )
        sync_s.add(cyc2)
        sync_s.flush()

        extra = [
            ("HCLTECH.NS", "IT & Technology", "TARGET_1_ACHIEVED", 7.0, 7000.0),
            ("WIPRO.NS", "IT & Technology", "TARGET_1_ACHIEVED", 5.5, 5500.0),
            ("TECHM.NS", "IT & Technology", "STOPPED_IN_PROFIT", 4.5, 4500.0),
            ("TATASTEEL.NS", "Metals & Mining", "STOPLOSS_HIT", -4.0, -4000.0),
            ("JSWSTEEL.NS", "Metals & Mining", "STOPLOSS_HIT", -4.5, -4500.0),
            ("HINDALCO.NS", "Metals & Mining", "STOPLOSS_HIT", -3.8, -3800.0),
            ("JINDALSTEL.NS", "Metals & Mining", "STOPLOSS_HIT", -3.5, -3500.0),
            ("LOSSCO.NS", "Smallcap Momentum", "STOPLOSS_HIT", -4.0, -4000.0),
            ("SBIN.NS", "Banking & Financials", "DAY_11_EXIT", 2.0, 2000.0),
            ("HDFCBANK.NS", "Banking & Financials", "DAY_11_EXIT", 1.5, 1500.0),
            ("ICICIBANK.NS", "Banking & Financials", "STOPPED_IN_PROFIT", 2.5, 2500.0),
            ("AXISBANK.NS", "Banking & Financials", "TARGET_1_ACHIEVED", 5.0, 5000.0),
            ("KOTAKBANK.NS", "Banking & Financials", "CARRIED_FORWARD", 9.0, 9000.0),  # Excluded from matured!
        ]
        _seed_matured_trades(sync_s, cyc.id, extra)
        _seed_matured_trades(sync_s, cyc2.id, [
            ("LOSSCO.NS", "Smallcap Momentum", "STOPLOSS_HIT", -3.5, -3500.0),
        ])

        res = await als.run_bayesian_queue_b_autotune(db, min_matured_samples=15, state_path=state_file)
        assert res["status"] == "updated"
        assert res["matured_count"] == 15  # CARRIED_FORWARD excluded
        assert "LOSSCO.NS" in res["cooldown_symbols"]
        assert 1.0 < res["sector_multipliers"]["IT & Technology"] <= 1.12
        assert 0.82 <= res["sector_multipliers"]["Metals & Mining"] < 1.0
    finally:
        sync_s.close()
        engine.dispose()


@pytest.mark.asyncio
async def test_live_degradation_triggers_defensive_recovery_and_vault_rollback(tmp_path, monkeypatch):
    qb_file = tmp_path / "queue_b_params.json"
    state_file = tmp_path / "auto_learning_state.json"
    monkeypatch.setattr(qbo, "QUEUE_B_PARAMS_PATH", str(qb_file))
    monkeypatch.setattr(qbo, "_cached_params", None)
    monkeypatch.setattr(qbo, "_cached_mtime", None)

    model_dir = tmp_path / "models"
    vault_dir = model_dir / "vault"
    model_dir.mkdir(parents=True, exist_ok=True)
    (model_dir / "lgb_model_largecap.txt").write_text("good_baseline_v1", encoding="utf-8")
    reg = ModelRegistry(model_dir=model_dir, vault_dir=vault_dir)
    reg.create_backup("pre_auto_20261212_020000", overwrite=True, actor="test")
    # Simulate bad newly-promoted weights
    (model_dir / "lgb_model_largecap.txt").write_text("bad_promoted_v2", encoding="utf-8")

    als.save_auto_learning_state({
        "enabled": True,
        "recovery_mode": "NORMAL",
        "last_auto_promoted_tag": "auto_promoted_20261212_020500",
        "last_auto_promoted_utc": datetime.now(timezone.utc).isoformat(),
        "previous_vault_tag": "pre_auto_20261212_020000",
    }, state_path=state_file)

    engine, sync_s, db = _sqlite_audit_db()
    try:
        cyc = SwingTradeAuditCycle(
            id=uuid.uuid4(),
            cycle_number=2,
            from_date=date(2026, 11, 26),
            to_date=date(2026, 12, 10),
            status="COMPLETED",
        )
        sync_s.add(cyc)
        sync_s.flush()
        # 20 poor matured trades -> 25% win rate < 45% -> triggers DEFENSIVE_RECOVERY + rollback
        bad_rows = [
            (f"L{i}.NS", "Metals & Mining", "STOPLOSS_HIT" if i < 15 else "TARGET_1_ACHIEVED", -4.0 if i < 15 else 3.0, -4000.0 if i < 15 else 3000.0)
            for i in range(20)
        ]
        _seed_matured_trades(sync_s, cyc.id, bad_rows)

        with patch.object(reg, "hot_reload_all_models", return_value=True):
            res = await als.evaluate_live_health_and_autorecover(
                db, window=25, min_samples=20, current_psi=0.18, state_path=state_file, registry=reg
            )

        assert res["recovery_mode"] == "DEFENSIVE_RECOVERY"
        assert res["action"] == "DEFENSIVE_AND_VAULT_ROLLBACK"
        assert res["rollback_tag"] == "pre_auto_20261212_020000"
        assert (model_dir / "lgb_model_largecap.txt").read_text(encoding="utf-8") == "good_baseline_v1"

        qb_after = qbo.load_queue_b_params(force_reload=True)
        assert qb_after["min_calibrated_win_prob"] >= 0.58
        assert qb_after["min_ev_pct_buy"] >= 2.2
    finally:
        sync_s.close()
        engine.dispose()


def test_gated_weekend_retrain_rejects_regression_and_restores_vault(tmp_path):
    model_dir = tmp_path / "models"
    vault_dir = model_dir / "vault"
    model_dir.mkdir(parents=True, exist_ok=True)
    weight_file = model_dir / "lgb_model_largecap.txt"
    weight_file.write_text("prod_weights_v1", encoding="utf-8")
    report_file = model_dir / "ensemble_oos_report.json"
    base_report = {
        "oos_classification": {"ensemble_calibrated": {"auc_roc": 0.603, "brier_score": 0.163}},
        "oos_portfolio_net_of_cost": {"profit_factor": 1.194, "max_drawdown_pct": 22.3},
    }
    report_file.write_text(json.dumps(base_report), encoding="utf-8")
    state_file = model_dir / "auto_learning_state.json"

    reg = ModelRegistry(model_dir=model_dir, vault_dir=vault_dir)

    def _bad_trainer(**kwargs):
        weight_file.write_text("regressed_weights_v2", encoding="utf-8")
        bad_report = {
            "oos_classification": {"ensemble_calibrated": {"auc_roc": 0.520, "brier_score": 0.210}},
            "oos_portfolio_net_of_cost": {"profit_factor": 0.85, "max_drawdown_pct": 45.0},
        }
        report_file.write_text(json.dumps(bad_report), encoding="utf-8")
        return bad_report

    with patch.object(reg, "hot_reload_all_models", return_value=True):
        res = als.run_gated_weekend_retrain(
            retrain_fn=_bad_trainer,
            state_path=state_file,
            report_path=report_file,
            registry=reg,
        )

    assert res["status"] == "rejected_restored_vault"
    assert res["promoted"] is False
    # Weight file and OOS report must be rolled back to prod_v1
    assert weight_file.read_text(encoding="utf-8") == "prod_weights_v1"
    restored_rpt = json.loads(report_file.read_text(encoding="utf-8"))
    assert restored_rpt["oos_classification"]["ensemble_calibrated"]["auc_roc"] == 0.603


def test_admin_auto_learning_toggle_auth_and_kill_switch(tmp_path, monkeypatch):
    state_file = tmp_path / "auto_learning_state.json"
    monkeypatch.setattr(als, "AUTO_LEARNING_STATE_PATH", state_file)

    client = TestClient(app)
    r_unauth = client.post("/api/admin/models/auto-learning/toggle", json={"enabled": False})
    assert r_unauth.status_code in (401, 403)

    admin_user = User(
        id=uuid.uuid4(),
        email="admin_auto@example.com",
        hashed_password="x",
        name="Admin Auto",
        is_admin=True,
    )
    app.dependency_overrides[get_current_user] = lambda: admin_user
    app.dependency_overrides[require_admin] = lambda: admin_user
    token = create_access_token({"sub": str(admin_user.id)})
    try:
        r_pause = client.post(
            "/api/admin/models/auto-learning/toggle",
            json={"enabled": False},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert r_pause.status_code == 200
        assert r_pause.json()["auto_learning"]["enabled"] is False

        r_sc = client.get("/api/admin/models/scorecard", headers={"Authorization": f"Bearer {token}"})
        assert r_sc.status_code == 200
        assert r_sc.json()["auto_learning"]["enabled"] is False

        # Re-enable cleanly
        r_en = client.post(
            "/api/admin/models/auto-learning/toggle",
            json={"enabled": True},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert r_en.status_code == 200
        assert r_en.json()["auto_learning"]["enabled"] is True
    finally:
        app.dependency_overrides.clear()
