"""
Unit tests for FyersRateGovernor: pacing, single-flight coalescing, priority scheduling, and adaptive backoff.
"""

import asyncio
import time
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from backend.services.fyers_rate_governor import (
    FyersRateGovernor,
    PRIORITY_USER_ACTION,
    PRIORITY_INTERACTIVE,
    PRIORITY_BACKGROUND,
)


@pytest.fixture
def fresh_governor():
    """Create a new isolated governor instance with fast 0.05s pacing for unit tests."""
    gov = FyersRateGovernor(min_spacing_seconds=0.05)
    return gov


@pytest.mark.asyncio
async def test_governor_enforces_spacing(fresh_governor):
    """Verify sequential requests are spaced by at least min_spacing seconds."""
    timestamps = []

    async def mock_call():
        timestamps.append(time.monotonic())
        return {"s": "ok"}

    # Fire 3 requests through the governor
    t0 = time.monotonic()
    await fresh_governor.execute(mock_call)
    await fresh_governor.execute(mock_call)
    await fresh_governor.execute(mock_call)
    elapsed = time.monotonic() - t0

    # 3 calls with 0.05s spacing should take at least ~0.09s total
    assert len(timestamps) == 3
    assert elapsed >= 0.09
    assert timestamps[1] - timestamps[0] >= 0.04
    assert timestamps[2] - timestamps[1] >= 0.04


@pytest.mark.asyncio
async def test_single_flight_coalescing(fresh_governor):
    """Verify concurrent identical requests only execute the underlying call once."""
    call_count = 0

    async def slow_mock_call():
        nonlocal call_count
        call_count += 1
        await asyncio.sleep(0.06)
        return {"price": 2500.5, "symbol": "NSE:RELIANCE-EQ"}

    # Dispatch 4 concurrent requests for the exact same coalescing_key
    tasks = [
        fresh_governor.execute(slow_mock_call, priority=PRIORITY_USER_ACTION, coalescing_key="quote:RELIANCE")
        for _ in range(4)
    ]
    results = await asyncio.gather(*tasks)

    # Underlying function should only execute ONCE
    assert call_count == 1
    # All 4 callers receive the exact identical result
    assert len(results) == 4
    for res in results:
        assert res["price"] == 2500.5
        assert res["symbol"] == "NSE:RELIANCE-EQ"

    # Coalesced hit metric should be incremented (3 coalesced hits)
    metrics = fresh_governor.get_metrics()
    assert metrics["coalesced_hits"] == 3
    assert metrics["total_dispatched"] == 1


@pytest.mark.asyncio
async def test_adaptive_backoff_on_429(fresh_governor):
    """Verify governor pauses and retries when Fyers responds with -360/429 rate limit."""
    call_attempts = 0

    async def rate_limited_call():
        nonlocal call_attempts
        call_attempts += 1
        if call_attempts == 1:
            return {"code": -360, "message": "Plan rate limit reached"}
        return {"s": "ok", "d": [{"v": {"lp": 100.0}}]}

    # Mock trigger_backoff duration to be short for tests
    with patch.object(fresh_governor, "trigger_backoff") as mock_backoff:
        res = await fresh_governor.execute(rate_limited_call, priority=PRIORITY_USER_ACTION)
        assert mock_backoff.called
        # Should have retried and returned successful second attempt
        assert call_attempts == 2
        assert res["s"] == "ok"


@pytest.mark.asyncio
async def test_governor_telemetry_metrics(fresh_governor):
    """Verify get_metrics provides accurate live observability."""
    async def fast_call():
        return {"s": "ok"}

    await fresh_governor.execute(fast_call)
    await fresh_governor.execute(fast_call)

    metrics = fresh_governor.get_metrics()
    assert metrics["total_dispatched"] == 2
    assert metrics["min_spacing_ms"] == 50
    assert metrics["backoff_active"] is False
    assert metrics["inflight_count"] == 0


@pytest.mark.asyncio
async def test_coalesced_timeout_emits_zero_unretrieved_future_errors(fresh_governor):
    """
    Regression test for '[ERROR] asyncio: Future exception was never retrieved: TimeoutError()':
    When a coalesced execute() times out with or without waiters, the internal future's exception
    must not trigger orphaned asyncio event-loop errors, and backoff stays bounded <= 4.5s.
    """
    import gc

    loop = asyncio.get_running_loop()
    loop_errors = []
    prev_handler = loop.get_exception_handler()

    def _capture_handler(l, context):
        loop_errors.append(context.get("message", ""))

    loop.set_exception_handler(_capture_handler)
    try:
        async def slow_profile():
            await asyncio.sleep(0.30)
            return {"s": "ok"}

        # Single caller times out while holding a coalescing_key future
        with pytest.raises((asyncio.TimeoutError, TimeoutError)):
            await fresh_governor.execute(
                slow_profile,
                priority=PRIORITY_USER_ACTION,
                coalescing_key="settings:fyers:get_profile",
                timeout=0.05,
            )

        # Two concurrent callers where second times out before first fails
        async def failing_call():
            await asyncio.sleep(0.15)
            return {"s": "ok"}

        t1 = asyncio.create_task(
            fresh_governor.execute(
                failing_call,
                priority=PRIORITY_USER_ACTION,
                coalescing_key="candle:TCS.NS:D",
                timeout=0.06,
            )
        )
        t2 = asyncio.create_task(
            fresh_governor.execute(
                failing_call,
                priority=PRIORITY_USER_ACTION,
                coalescing_key="candle:TCS.NS:D",
                timeout=0.04,
            )
        )
        res = await asyncio.gather(t1, t2, return_exceptions=True)
        assert all(isinstance(r, (asyncio.TimeoutError, TimeoutError)) for r in res)

        # Even if a huge network cooldown (60s) is passed, governor pacing stays bounded <= 4.5s
        fresh_governor.trigger_backoff(60.0, reason="network glitch test")
        assert fresh_governor.get_metrics()["backoff_remaining_s"] <= 4.5

        # Simulate timeout DURING _acquire_permit while backoff is active (exact settings.py / fetch_candles bug)
        with pytest.raises((asyncio.TimeoutError, TimeoutError)):
            await fresh_governor.execute(
                slow_profile,
                priority=PRIORITY_USER_ACTION,
                coalescing_key="settings:fyers:get_profile:backoff",
                timeout=0.05,
            )

        gc.collect()
        await asyncio.sleep(0.05)
        assert not any("never retrieved" in msg.lower() for msg in loop_errors)
        assert fresh_governor.get_metrics()["inflight_count"] == 0
    finally:
        loop.set_exception_handler(prev_handler)


@pytest.mark.asyncio
async def test_settings_fyers_status_fast_returns_during_cooldown():
    """
    When Fyers rate-limit cooldown is active and force_refresh=False, /api/settings/fyers/status
    must fast-return RATE_LIMITED immediately without queuing behind a Fyers ping timeout.
    """
    import os
    from types import SimpleNamespace
    from httpx import ASGITransport, AsyncClient
    from backend.main import app
    from backend.core.auth import get_current_user
    from backend.core.database import get_db
    from backend.services.market_data import MarketDataService

    admin_u = SimpleNamespace(
        id="00000000-0000-0000-0000-000000000001",
        email="admin@stockai.com",
        is_admin=True,
        is_active=True,
        subscription_tier="PRO",
    )
    mock_db = AsyncMock()
    mock_db_res = MagicMock()
    mock_db_res.scalars.return_value.first.return_value = None
    mock_db.execute.return_value = mock_db_res

    app.dependency_overrides[get_current_user] = lambda: admin_u
    app.dependency_overrides[get_db] = lambda: mock_db

    MarketDataService.reset_fyers_health()
    MarketDataService._fyers_cooldown_until = time.time() + 30.0
    try:
        with patch.dict(os.environ, {"FYERS_CLIENT_ID": "APPID-100", "FYERS_ACCESS_TOKEN": "tok_preview_123456789012345"}), \
             patch("dotenv.dotenv_values", return_value={}), \
             patch("backend.core.cache.cache_get", new_callable=AsyncMock, return_value=None), \
             patch("backend.core.cache.cache_set", new_callable=AsyncMock), \
             patch("backend.services.fyers_rate_governor.fyers_rate_governor.execute", new_callable=AsyncMock) as mock_gov_exec:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                resp = await client.get("/api/settings/fyers/status")
            assert resp.status_code == 200
            data = resp.json()
            assert data["token_status"] == "RATE_LIMITED"
            assert data["fyers_live_ping"] is False
            mock_gov_exec.assert_not_called()
    finally:
        MarketDataService.reset_fyers_health()
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_ml_sentiment_concurrent_cancel_no_invalid_state():
    """
    Regression test for GET /api/ml/sentiment/PRIZOR.NS TraceID 8364311d ('invalid state'):
    Simulated client abort / cancellation on concurrent sentiment fetch must never crash the active call.
    """
    from types import SimpleNamespace
    import httpx
    from httpx import ASGITransport, AsyncClient
    from backend.main import app
    from backend.core.auth import get_current_user

    pro_u = SimpleNamespace(
        id="00000000-0000-0000-0000-000000000002",
        email="pro@stockai.com",
        is_admin=True,
        is_active=True,
        subscription_tier="PRO",
    )
    app.dependency_overrides[get_current_user] = lambda: pro_u

    class _FakeResp:
        status_code = 200
        text = "<rss><channel><item><title>PRIZOR reports strong quarter</title><link>https://example.com</link><pubDate>Tue, 02 Dec 2026 09:00:00 GMT</pubDate></item></channel></rss>"

    orig_get = httpx.AsyncClient.get

    async def selective_slow_get(self_client, url, *args, **kwargs):
        if "news.google.com" in str(url):
            await asyncio.sleep(0.08)
            return _FakeResp()
        return await orig_get(self_client, url, *args, **kwargs)

    try:
        with patch("backend.data.ingestion.news_scraper.cache_get", new_callable=AsyncMock, return_value=None), \
             patch("backend.data.ingestion.news_scraper.cache_set", new_callable=AsyncMock), \
             patch("httpx.AsyncClient.get", new=selective_slow_get):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                t_abort = asyncio.create_task(client.get("/api/ml/sentiment/PRIZOR.NS"))
                t_keep = asyncio.create_task(client.get("/api/ml/sentiment/PRIZOR.NS"))
                await asyncio.sleep(0.015)
                t_abort.cancel()
                try:
                    await t_abort
                except asyncio.CancelledError:
                    pass
                resp = await t_keep
            assert resp.status_code == 200
            body = resp.json()
            assert body["symbol"] == "PRIZOR.NS"
            assert "sentiment" in body
    finally:
        app.dependency_overrides.clear()
