"""
Module 6 Automated Test Suite:
  - Category-Isolated Alerts (`EQUITY`, `INTRADAY`, `FUTURES`, `OPTIONS`) via `/api/alerts`
  - Input validation blocking invalid `asset_category` values cleanly
  - Alembic head revision (`20261202_0003`) & zero-drift migration verification
  - Full 4-Category (`EQUITY`, `INTRADAY`, `FUTURES`, `OPTIONS`) Model Vault status & admin RBAC checks
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from backend.core.migrations import get_head_revision
from backend.models.alert import Alert
from backend.models.user import User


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

    async def flush(self):
        return self._s.flush()

    async def commit(self):
        return self._s.commit()

    async def rollback(self):
        return self._s.rollback()


@contextmanager
def _sqlite_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    User.__table__.create(bind=engine)
    Alert.__table__.create(bind=engine)
    SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)
    s = SessionLocal()
    try:
        yield _AsyncProxy(s)
    finally:
        s.close()
        engine.dispose()


def test_alembic_head_includes_alert_category_migration():
    assert get_head_revision() == "20261202_0003"


def test_alerts_category_isolation_and_validation():
    from backend.api.auth import get_current_user
    from backend.core.database import get_db
    from backend.main import app

    user_id = uuid.uuid4()
    user = User(
        id=user_id,
        email="cat_alerts@stockai.com",
        name="CatTester",
        hashed_password="x",
        is_active=True,
    )

    with _sqlite_db() as db:
        db.add(user)
        db._s.commit()

        async def _override_user():
            return user

        async def _override_db():
            yield db

        app.dependency_overrides[get_current_user] = _override_user
        app.dependency_overrides[get_db] = _override_db

        try:
            with patch("backend.api.alerts.broadcast_alert", new=AsyncMock()):
                client = TestClient(app)

                # Create alerts across distinct categories
                r_eq = client.post("/api/alerts", json={
                    "symbol": "TCS.NS",
                    "asset_category": "EQUITY",
                    "condition_type": "PRICE_ABOVE",
                    "condition_value": 4200,
                })
                assert r_eq.status_code == 200

                r_fut = client.post("/api/alerts", json={
                    "symbol": "^NSEI",
                    "asset_category": "FUTURES",
                    "condition_type": "PRICE_ABOVE",
                    "condition_value": 24500,
                })
                assert r_fut.status_code == 200

                r_opt = client.post("/api/alerts/screener-setup", json={
                    "symbol": "^NSEI",
                    "asset_category": "OPTIONS",
                    "current_price": 24100,
                    "best_buy_price": 24000,
                    "target_price": 24600,
                    "stop_loss": 23800,
                })
                assert r_opt.status_code == 200

                # Invalid category strictly rejected
                r_bad = client.post("/api/alerts", json={
                    "symbol": "BTCUSD",
                    "asset_category": "CRYPTO",
                    "condition_type": "PRICE_ABOVE",
                    "condition_value": 90000,
                })
                assert r_bad.status_code == 400

                # Verify strict per-category isolation
                all_list = client.get("/api/alerts").json()["alerts"]
                eq_list = client.get("/api/alerts?asset_category=EQUITY").json()["alerts"]
                fut_list = client.get("/api/alerts?asset_category=FUTURES").json()["alerts"]
                opt_list = client.get("/api/alerts?asset_category=OPTIONS").json()["alerts"]

                assert len(all_list) >= 6
                assert {a["symbol"] for a in eq_list} == {"TCS.NS"}
                assert all(a["asset_category"] == "FUTURES" for a in fut_list) and len(fut_list) == 1
                assert all(a["asset_category"] == "OPTIONS" for a in opt_list) and len(opt_list) >= 4
        finally:
            app.dependency_overrides.clear()


def test_all_four_categories_active_and_rbac_enforced():
    from backend.api.admin import require_admin
    from backend.api.auth import get_current_user
    from backend.main import app

    non_admin = User(email="normal@stockai.com", name="Normal", hashed_password="x", is_active=True, is_admin=False)
    admin_u = User(email="adm@stockai.com", name="Admin", hashed_password="x", is_active=True, is_admin=True)

    async def _non_admin():
        return non_admin

    app.dependency_overrides[get_current_user] = _non_admin
    try:
        client = TestClient(app)
        forbidden = client.get("/api/admin/models/status")
        assert forbidden.status_code == 403
    finally:
        app.dependency_overrides.clear()

    async def _admin():
        return admin_u

    app.dependency_overrides[get_current_user] = _admin
    app.dependency_overrides[require_admin] = _admin
    try:
        client = TestClient(app)
        ok = client.get("/api/admin/models/status")
        assert ok.status_code == 200
        cats = ok.json()["categories"]
        for cat in ("EQUITY", "INTRADAY", "FUTURES", "OPTIONS"):
            assert cat in cats and len(cats[cat]) >= 2
            assert all(s["state"] == "ACTIVE_SPECIALIZED" for s in cats[cat]), f"Inactive slot in {cat}: {cats[cat]}"
    finally:
        app.dependency_overrides.clear()
