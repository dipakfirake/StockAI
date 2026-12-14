from __future__ import annotations

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend.api.admin import require_admin
from backend.core.auth import create_access_token, get_current_user
from backend.main import app
from backend.models.user import User
from backend.services.eval_harness import run_all_evals_suite, run_phase4_eval_suite


@pytest.mark.asyncio
async def test_phase4_eval_suite_all_pass():
    res = await run_phase4_eval_suite()
    assert res["total_evals"] == 20
    failed = [r for r in res["results"] if not r["passed"]]
    assert res["evals_passed"] == 20, f"Failed Phase 4 evals: {failed}"

    combined = await run_all_evals_suite()
    assert combined["total_evals"] == 62
    assert combined["evals_passed"] == 62


def test_admin_models_scorecard_auth_and_contract():
    client = TestClient(app)
    r_unauth = client.get("/api/admin/models/scorecard")
    assert r_unauth.status_code in (401, 403)

    admin_user = User(
        id=uuid4(),
        email="admin_p4@example.com",
        hashed_password="x",
        name="Admin P4",
        is_admin=True,
    )
    app.dependency_overrides[get_current_user] = lambda: admin_user
    app.dependency_overrides[require_admin] = lambda: admin_user
    token = create_access_token({"sub": str(admin_user.id)})
    try:
        r_ok = client.get("/api/admin/models/scorecard", headers={"Authorization": f"Bearer {token}"})
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert "reports" in body
        assert "queue_b" in body
        assert "fyers_daily_quota" in body
    finally:
        app.dependency_overrides.clear()
