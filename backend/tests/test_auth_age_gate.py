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
