from datetime import datetime, timedelta, timezone
import pytest
from fastapi import HTTPException
from backend.api.auth import _validate_minimum_age


def test_validate_minimum_age_accepts_adult_and_none():
    _validate_minimum_age(None)
    adult_dob = (datetime.now(timezone.utc).date() - timedelta(days=365 * 20)).strftime("%Y-%m-%d")
    _validate_minimum_age(adult_dob)


def test_validate_minimum_age_rejects_under_18_and_future():
    minor_dob = (datetime.now(timezone.utc).date() - timedelta(days=365 * 16)).strftime("%Y-%m-%d")
    with pytest.raises(HTTPException) as exc_info:
        _validate_minimum_age(minor_dob)
    assert exc_info.value.status_code == 400
    assert "18 years" in exc_info.value.detail

    future_dob = (datetime.now(timezone.utc).date() + timedelta(days=10)).strftime("%Y-%m-%d")
    with pytest.raises(HTTPException) as exc_fut:
        _validate_minimum_age(future_dob)
    assert exc_fut.value.status_code == 400


@pytest.mark.asyncio
async def test_google_auth_requires_18plus_for_new_user(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock
    from backend.api import auth as auth_mod

    monkeypatch.setattr(
        auth_mod,
        "verify_google_id_token",
        AsyncMock(return_value={"email": "teen@gmail.com", "email_verified": "true", "name": "Teen User"}),
    )

    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = None
    mock_db = MagicMock()
    mock_db.execute = AsyncMock(return_value=mock_result)
    mock_req = MagicMock()
    mock_req.headers = {}
    mock_req.client = None
    mock_resp = MagicMock()

    # Without DOB -> must NOT register; must request age verification
    res = await auth_mod.google_auth(
        auth_mod.GoogleAuthRequest(credential="fake-token"),
        mock_req,
        mock_resp,
        mock_db,
    )
    assert res["age_verification_required"] is True

    # With under-18 DOB -> must reject with HTTP 400
    minor_dob = (datetime.now(timezone.utc).date() - timedelta(days=365 * 16)).strftime("%Y-%m-%d")
    with pytest.raises(HTTPException) as exc_minor:
        await auth_mod.google_auth(
            auth_mod.GoogleAuthRequest(credential="fake-token", date_of_birth=minor_dob),
            mock_req,
            mock_resp,
            mock_db,
        )
    assert exc_minor.value.status_code == 400
    assert "18 years" in exc_minor.value.detail
