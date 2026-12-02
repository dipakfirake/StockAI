"""
Module 0 Automated Test Suite: Versioned Model Registry, SHA-256 Vault Backups,
Atomic Rollback with Live Hot-Reload, Path-Traversal Defense & Step-Up TOTP RBAC.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pyotp
import pytest
from fastapi.testclient import TestClient

from backend.core.auth import create_access_token
from backend.core.encryption import encrypt_secret
from backend.models.user import User
from backend.services.ml.model_registry import ModelRegistry, model_registry


def test_model_registry_catalog_covers_all_four_categories_and_subcategories():
    """Verify catalog defines EQUITY (4 caps), INTRADAY (2 regimes), FUTURES (2), OPTIONS (3)."""
    status_data = model_registry.get_registry_status()
    cats = status_data["categories"]
    assert set(cats.keys()) == {"EQUITY", "INTRADAY", "FUTURES", "OPTIONS"}

    eq_subs = {item["sub_category"] for item in cats["EQUITY"]}
    assert {"LARGE_CAP", "MID_CAP", "SMALL_CAP", "MICRO_CAP"}.issubset(eq_subs)

    int_subs = {item["sub_category"] for item in cats["INTRADAY"]}
    assert {"TREND_BURST", "STEADY_REVERSION"} == int_subs

    fut_subs = {item["sub_category"] for item in cats["FUTURES"]}
    assert {"INDEX_FUTURES", "STOCK_FUTURES"} == fut_subs

    opt_subs = {item["sub_category"] for item in cats["OPTIONS"]}
    assert {"CALL_CE", "PUT_PE", "VOLATILITY_REGIME"} == opt_subs

    # Verify live baseline vault snapshot exists & passes SHA-256 verification cleanly
    ver = model_registry.verify_backup("v1_baseline_20261202")
    assert ver["integrity_ok"] is True
    assert ver["file_count"] >= 8
    assert ver["mismatches"] == []


def test_model_registry_backup_tamper_detection_and_atomic_rollback(tmp_path: Path):
    """Verify SHA-256 integrity blocks corrupted backups and rollback restores clean artifacts."""
    mdir = tmp_path / "models"
    vdir = mdir / "vault"
    mdir.mkdir(parents=True)

    (mdir / "lgb_model_largecap.txt").write_text("LGB_V1_GOOD_WEIGHTS", encoding="utf-8")
    (mdir / "lgb_model_smallcap.txt").write_text("SMALL_V1_GOOD_WEIGHTS", encoding="utf-8")

    reg = ModelRegistry(model_dir=mdir, vault_dir=vdir)
    manifest = reg.create_backup("v1_safe", description="Clean baseline", actor="test@stockai.com")
    assert manifest["file_count"] == 2
    assert reg.verify_backup("v1_safe")["integrity_ok"] is True

    # Simulate bad retrain overwriting live weights
    (mdir / "lgb_model_largecap.txt").write_text("CORRUPTED_RETRAIN_V2", encoding="utf-8")

    with patch.object(ModelRegistry, "hot_reload_all_models", return_value=True) as mock_reload:
        rb = reg.rollback_to_backup("v1_safe", hot_reload=True, actor="admin@stockai.com")
        assert rb["integrity_verified"] is True
        assert rb["hot_reloaded"] is True
        assert rb["pre_rollback_tag"] is not None
        assert mock_reload.called
        assert (mdir / "lgb_model_largecap.txt").read_text(encoding="utf-8") == "LGB_V1_GOOD_WEIGHTS"

    # Now tamper with backup file directly -> verify_backup MUST fail and rollback MUST abort
    (vdir / "v1_safe" / "lgb_model_largecap.txt").write_text("TAMPERED_BYTE", encoding="utf-8")
    ver_bad = reg.verify_backup("v1_safe")
    assert ver_bad["integrity_ok"] is False
    assert "lgb_model_largecap.txt" in ver_bad["mismatches"]

    with pytest.raises(ValueError, match="SHA-256 verification"):
        reg.rollback_to_backup("v1_safe", hot_reload=False)


def test_model_registry_rejects_path_traversal_tags(tmp_path: Path):
    reg = ModelRegistry(model_dir=tmp_path, vault_dir=tmp_path / "vault")
    for bad_tag in ("../etc", "..\\models", "a/b", "v1;rm -rf", ""):
        with pytest.raises(ValueError):
            reg.validate_tag(bad_tag)


def test_model_ops_admin_api_enforces_rbac_and_stepup_mfa(tmp_path: Path):
    """Verify /api/admin/models/* enforces admin RBAC + TOTP Step-Up MFA + no host path leaks."""
    from backend.main import app
    from backend.api.auth import get_current_user

    secret = pyotp.random_base32()
    admin_user = User(
        email="admin@stockai.com",
        name="Admin",
        hashed_password="x",
        is_admin=True,
        is_active=True,
        totp_enabled=True,
        totp_secret_encrypted=encrypt_secret(secret),
    )
    normal_user = User(
        email="user@stockai.com",
        name="User",
        hashed_password="x",
        is_admin=False,
        is_active=True,
        totp_enabled=False,
    )

    mdir = tmp_path / "models"
    mdir.mkdir(parents=True)
    (mdir / "lgb_model_largecap.txt").write_text("PROD_MODEL", encoding="utf-8")
    temp_reg = ModelRegistry(model_dir=mdir, vault_dir=mdir / "vault")

    current = {"u": normal_user}

    async def _override_user():
        return current["u"]

    app.dependency_overrides[get_current_user] = _override_user
    try:
        with patch("backend.api.model_ops.model_registry", temp_reg), \
             patch("backend.services.ml.model_registry.ModelRegistry.hot_reload_all_models", return_value=True):
            client = TestClient(app)

            # 1. Non-admin MUST receive HTTP 403
            r_unauth = client.get("/api/admin/models/status")
            assert r_unauth.status_code == 403

            # 2. Admin can read status cleanly without any absolute filesystem path leaks
            current["u"] = admin_user
            r_status = client.get("/api/admin/models/status")
            assert r_status.status_code == 200
            body_text = json.dumps(r_status.json())
            assert str(tmp_path) not in body_text
            assert "categories" in r_status.json()

            # 3. Admin WITH totp_enabled MUST provide Step-Up TOTP code for mutating backup/rollback
            r_no_mfa = client.post("/api/admin/models/backup", json={"tag": "test_snap", "description": "no mfa"})
            assert r_no_mfa.status_code == 403
            assert r_no_mfa.headers.get("X-StepUp-Required") == "totp"

            # 4. Valid TOTP code allows backup -> overwrite -> rollback cycle cleanly
            valid_code = pyotp.TOTP(secret).now()
            r_bak = client.post(
                "/api/admin/models/backup",
                json={"tag": "test_snap_v1", "description": "unit test backup"},
                headers={"X-Admin-TOTP": valid_code},
            )
            assert r_bak.status_code == 200
            assert r_bak.json()["backup"]["file_count"] == 1

            (mdir / "lgb_model_largecap.txt").write_text("BAD_OVERWRITE", encoding="utf-8")
            r_rb = client.post(
                "/api/admin/models/rollback",
                json={"tag": "test_snap_v1", "hot_reload": True},
                headers={"X-Admin-TOTP": pyotp.TOTP(secret).now()},
            )
            assert r_rb.status_code == 200
            assert r_rb.json()["restored_tag"] == "test_snap_v1"
            assert (mdir / "lgb_model_largecap.txt").read_text(encoding="utf-8") == "PROD_MODEL"
    finally:
        app.dependency_overrides.clear()
