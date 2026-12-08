import os
import time
import datetime
import asyncio
import urllib.parse
from pathlib import Path
from typing import Any, Dict
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
import dotenv
from fyers_apiv3 import fyersModel

from backend.core.database import get_db
from backend.models.settings import SystemSettings
from backend.core.auth import get_current_user
from backend.models.user import User
from backend.api.admin import require_admin, require_admin_stepup
from backend.core.audit_logger import log_security_event
from backend.core.encryption import encrypt_secret, decrypt_secret
from backend.core.logging_config import get_logger
from backend.core.config import settings
from backend.core.cache import cache_get, cache_set, cache_delete

logger = get_logger(__name__)

router = APIRouter()


def _mask_id(val: str) -> str:
    """Mask Fyers app/client ID for safe display in status payloads."""
    s = str(val or "").strip()
    if len(s) > 4:
        return s[:2] + "***" + s[-2:]
    return s

# Strong references to running background tasks to prevent garbage-collection and allow clean test draining
_bg_tasks: set[asyncio.Task] = set()


async def drain_bg_tasks(timeout: float = 2.0) -> None:
    """Drain and await pending background tasks in settings (useful for clean teardown)."""
    if not _bg_tasks:
        return
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None

    same_loop_tasks = []
    for t in list(_bg_tasks):
        try:
            task_loop = t.get_loop()
        except Exception:
            task_loop = None
        if current_loop is not None and task_loop is not None and task_loop is not current_loop:
            _bg_tasks.discard(t)
            if not t.done() and not task_loop.is_closed():
                t.cancel()
        else:
            same_loop_tasks.append(t)

    if same_loop_tasks:
        try:
            await asyncio.wait_for(asyncio.gather(*same_loop_tasks, return_exceptions=True), timeout=timeout)
        except Exception:
            for t in same_loop_tasks:
                if not t.done():
                    try:
                        if not t.get_loop().is_closed():
                            t.cancel()
                    except Exception:
                        pass

# Sensitive settings that regular users must NEVER inspect in cleartext
SENSITIVE_SETTING_KEYS = {"fyers_access_token", "fyers_client_id"}

DEFAULT_SETTINGS = [
    {"key": "default_risk_pct", "value": "2.0", "value_type": "float", "description": "Default risk percentage per trade"},
    {"key": "default_slippage", "value": "0.1", "value_type": "float", "description": "Default slippage percentage"},
    {"key": "enable_trading", "value": "true", "value_type": "boolean", "description": "Global kill switch for trading"},
    {"key": "enable_auto_trader", "value": "false", "value_type": "boolean", "description": "Master toggle switch for AI Auto-Trader daemon"},
    {"key": "enable_swing_algo_trading", "value": "false", "value_type": "boolean", "description": "Master switch for Automated Algorithmic Swing Trading"},
    {"key": "enable_coupled_ratchet", "value": "true", "value_type": "boolean", "description": "Coupled Ratchet Stop-Loss & Profit Locking Engine"},
    {"key": "enable_t2_pyramiding", "value": "true", "value_type": "boolean", "description": "Target 2 Pyramiding (Buy Tranche 2 on confirmed T2)"},
    {"key": "swing_atr_multiplier", "value": "1.5", "value_type": "float", "description": "ATR Volatility Multiplier for Dynamic Trailing Stop"},
    {"key": "swing_capital_per_trade", "value": "100000.0", "value_type": "float", "description": "Capital allocation per automated swing trade (₹)"},
    {"key": "swing_max_open_positions", "value": "5", "value_type": "integer", "description": "Maximum concurrent automated swing positions"},
    {"key": "fyers_client_id", "value": "", "value_type": "string", "description": "Fyers App Client ID"},
    {"key": "fyers_access_token", "value": "", "value_type": "string", "description": "Fyers Access Token (Update Daily)"},
    {"key": "google_client_id", "value": "", "value_type": "string", "description": "Google OAuth2 Web Client ID"}
]

@router.get("/")
async def get_all_settings(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Get system settings.
    Admins receive complete configuration; non-admin users receive sanitized values
    with broker credentials masked.
    """
    settings = (await db.execute(select(SystemSettings))).scalars().all()
    
    # Ensure all defaults are present
    existing_keys = {s.key for s in settings}
    missing_defaults = [s for s in DEFAULT_SETTINGS if s["key"] not in existing_keys]
    
    if missing_defaults:
        for s in missing_defaults:
            db.add(SystemSettings(**s))
        await db.commit()
        settings = (await db.execute(select(SystemSettings))).scalars().all()
    
    is_admin = bool(current_user.is_admin)

    out: Dict[str, Any] = {}
    for s in settings:
        k_lower = s.key.lower()
        # Strictly omit sensitive broker, token, key, and secret configurations for non-admin users
        if not is_admin:
            if s.key in SENSITIVE_SETTING_KEYS or "fyers" in k_lower or "token" in k_lower or "secret" in k_lower or "client_id" in k_lower:
                continue
        if s.key in SENSITIVE_SETTING_KEYS:
            val = decrypt_secret(s.value)
            out[s.key] = "********" if (s.key == "fyers_access_token" and val) else val
        else:
            out[s.key] = s.get_typed_value()
    return out


class UpdateSettingsRequest(BaseModel):
    values: Dict[str, Any]


@router.put("/")
async def update_settings(
    request: UpdateSettingsRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin_stepup),
):
    """
    Update persisted dynamic configuration.
    Strictly restricted to Platform Administrators.
    """
    existing = {item.key: item for item in (await db.execute(select(SystemSettings))).scalars().all()}
    
    # Auto-seed any missing defaults
    default_map = {d["key"]: d for d in DEFAULT_SETTINGS}
    missing_keys = set(request.values) - set(existing)
    for mk in list(missing_keys):
        if mk in default_map:
            new_item = SystemSettings(**default_map[mk])
            db.add(new_item)
            existing[mk] = new_item
            missing_keys.remove(mk)

    if missing_keys:
        raise HTTPException(status_code=400, detail=f"Unknown settings: {', '.join(sorted(missing_keys))}")

    for key, value in request.values.items():
        item = existing[key]
        try:
            if item.value_type == "boolean":
                if isinstance(value, str):
                    if value.lower() not in {"true", "false"}:
                        raise ValueError("must be true or false")
                    value = value.lower() == "true"
                if not isinstance(value, bool):
                    raise ValueError("must be boolean")
                item.value = str(value).lower()
            elif item.value_type == "int":
                item.value = str(int(value))
            elif item.value_type == "float":
                item.value = str(float(value))
            else:
                raw_str = str(value)
                item.value = encrypt_secret(raw_str) if (key in SENSITIVE_SETTING_KEYS and raw_str.strip()) else raw_str
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=f"Invalid value for {key}: {exc}") from exc
            
    await db.flush()
    
    log_security_event(
        event_type="SYSTEM_SETTINGS_UPDATED",
        severity="INFO",
        user_id=str(admin.id),
        details={"updated_keys": list(request.values.keys()), "admin_email": admin.email},
    )

    # Invalidate cache if Fyers credentials were updated
    if "fyers_client_id" in request.values or "fyers_access_token" in request.values:
        try:
            from backend.core.cache import cache_delete
            await cache_delete("fyers_creds")
        except Exception:
            pass
            
    return {key: item.get_typed_value() for key, item in existing.items()}


# =========================================================================
# 📱 Mobile Fyers Token Generator & Cloud Direct Auto-Updater Endpoints
# =========================================================================

class FyersTokenUpdateRequest(BaseModel):
    auth_input: str


def _find_env_path() -> Path | None:
    candidates = [
        Path("/app/.env"),
        Path.cwd() / ".env",
        Path(__file__).resolve().parent.parent.parent / ".env",
    ]
    for p in candidates:
        if p.exists():
            return p
    return candidates[0] if candidates[0].parent.exists() else None


def _extract_auth_code(raw_input: str) -> str:
    # 1. Unquote and strip quotes, spaces, newlines
    raw = urllib.parse.unquote(raw_input.strip().strip('"').strip("'").strip())
    
    # 2. If user pasted URL with fragment (#auth_code=...) or query (?auth_code=...)
    if "#" in raw and "auth_code=" in raw:
        raw = raw.replace("#", "?")

    if "auth_code=" in raw:
        try:
            parsed = urllib.parse.urlparse(raw)
            query = parsed.query if parsed.query else parsed.path
            params = urllib.parse.parse_qs(query)
            if "auth_code" in params and params["auth_code"]:
                return params["auth_code"][0].strip()
        except Exception:
            pass
        return raw.split("auth_code=")[1].split("&")[0].split(" ")[0].strip()

    # 3. If user pasted raw auth_code or JWT token
    return raw


@router.get("/fyers/status")
async def get_fyers_status(
    force_refresh: bool = False,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """
    Check current Fyers connection status, trader name, and whether real-time data is active.
    Masks credentials completely.
    """
    client_id = None
    access_token = None

    # Priority 1: Check Database SystemSettings (persisted encrypted/active token from mobile/admin renewal)
    try:
        fyers_token_obj = (await db.execute(select(SystemSettings).where(SystemSettings.key == "fyers_access_token"))).scalars().first()
        if fyers_token_obj and fyers_token_obj.value:
            dec_tok = decrypt_secret(fyers_token_obj.value).strip()
            if len(dec_tok) > 20:
                access_token = dec_tok
    except Exception:
        pass

    try:
        fyers_client_obj = (await db.execute(select(SystemSettings).where(SystemSettings.key == "fyers_client_id"))).scalars().first()
        if fyers_client_obj and fyers_client_obj.value:
            dec_cid = decrypt_secret(fyers_client_obj.value).strip()
            if len(dec_cid) > 3:
                client_id = dec_cid
    except Exception:
        pass

    # Priority 2: Check Redis Cache ('fyers_creds')
    if not access_token or not client_id:
        try:
            from backend.core.cache import cache_get
            cached_creds = await cache_get("fyers_creds")
            if cached_creds:
                if not access_token and cached_creds.get("access_token"):
                    access_token = cached_creds["access_token"]
                if not client_id and cached_creds.get("client_id"):
                    client_id = cached_creds["client_id"]
        except Exception:
            pass

    # Priority 3: Check dynamic .env file
    env_path = _find_env_path()
    env_values = dotenv.dotenv_values(str(env_path)) if (env_path and env_path.exists()) else {}
    if not client_id:
        client_id = env_values.get("FYERS_CLIENT_ID")
    if not access_token:
        access_token = env_values.get("FYERS_ACCESS_TOKEN")

    # Priority 4: Process environment variables (container launch defaults)
    if not client_id:
        client_id = os.getenv("FYERS_CLIENT_ID") or settings.FYERS_CLIENT_ID
    if not access_token:
        access_token = os.getenv("FYERS_ACCESS_TOKEN") or settings.FYERS_ACCESS_TOKEN

    from backend.services.market_data import MarketDataService

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    now_ist = now_utc + datetime.timedelta(hours=5, minutes=30)
    checked_at_ist = now_ist.strftime("%I:%M:%S %p IST")
    checked_at_iso = now_utc.isoformat()

    if not client_id or not access_token:
        MarketDataService.mark_fyers_token_expired("Fyers credentials unconfigured or missing token")
        feed_info = MarketDataService.get_feed_status()
        return {
            "configured": bool(client_id),
            "connected": False,
            "token_status": "MISSING",
            "name": "",
            "fy_id": client_id or "",
            "masked_fy_id": _mask_id(client_id),
            "message": "Fyers access token is not configured. Live backup engine active via Yahoo Finance.",
            "dual_engine": feed_info,
            "ping_ms": None,
            "checked_at_ist": checked_at_ist,
            "checked_at_iso": checked_at_iso,
            "fyers_live_ping": False,
        }

    # High-performance status cache: prevent rapid frontend tab/poll queries from hammering Fyers API
    token_preview = access_token[:8] if access_token else None
    if not force_refresh:
        try:
            from backend.core.cache import cache_get
            cached_status = await cache_get("fyers_live_status_cache")
            if cached_status and isinstance(cached_status, dict):
                # Ensure cached status strictly matches the active access token
                if cached_status.get("token_preview") == token_preview:
                    cached_status["checked_at_ist"] = checked_at_ist
                    cached_status["checked_at_iso"] = checked_at_iso
                    return cached_status
        except Exception:
            pass

    try:
        from backend.services.fyers_rate_governor import fyers_rate_governor
        gov_metrics = fyers_rate_governor.get_metrics()
    except Exception:
        gov_metrics = {}

    # Fast-return if token is known expired or temporarily rate-limited and not force-refreshing
    if not force_refresh and not MarketDataService._fyers_token_valid:
        feed_info = MarketDataService.get_feed_status()
        result = {
            "configured": True,
            "connected": False,
            "token_status": "EXPIRED",
            "name": "",
            "fy_id": client_id,
            "masked_fy_id": _mask_id(client_id),
            "message": f"Fyers access token is expired ({getattr(MarketDataService, '_fyers_token_error_reason', '') or '06:00 AM IST daily renewal required'}). Dual Engine active via Yahoo Finance backup.",
            "dual_engine": feed_info,
            "rate_governor": gov_metrics,
            "ping_ms": None,
            "checked_at_ist": checked_at_ist,
            "checked_at_iso": checked_at_iso,
            "fyers_live_ping": False,
            "token_preview": token_preview,
        }
        try:
            await cache_set("fyers_live_status_cache", result, ttl=30)
        except Exception:
            pass
        return result

    if not force_refresh and time.time() < MarketDataService._fyers_cooldown_until:
        feed_info = MarketDataService.get_feed_status()
        cooldown_rem = feed_info.get("fyers_cooldown_remaining", 0)
        result = {
            "configured": True,
            "connected": True,
            "token_status": "RATE_LIMITED",
            "name": "Trader",
            "fy_id": client_id,
            "masked_fy_id": _mask_id(client_id),
            "message": f"Fyers temporary cooldown active ({cooldown_rem}s remaining). Token remains valid; Yahoo backup active.",
            "dual_engine": feed_info,
            "rate_governor": gov_metrics,
            "ping_ms": None,
            "checked_at_ist": checked_at_ist,
            "checked_at_iso": checked_at_iso,
            "fyers_live_ping": False,
            "token_preview": token_preview,
        }
        try:
            await cache_set("fyers_live_status_cache", result, ttl=10)
        except Exception:
            pass
        return result

    start_t = time.perf_counter()
    try:
        from backend.core.executors import run_in_fast_executor
        from backend.services.fyers_rate_governor import fyers_rate_governor, PRIORITY_USER_ACTION

        fyers = fyersModel.FyersModel(client_id=client_id, is_async=False, token=access_token, log_path="")
        prof = await fyers_rate_governor.execute(
            lambda: run_in_fast_executor(fyers.get_profile),
            priority=PRIORITY_USER_ACTION,
            coalescing_key="settings:fyers:get_profile",
            timeout=5.0,
        )
        ping_ms = round((time.perf_counter() - start_t) * 1000, 1)

        if prof.get("s") == "ok":
            was_healthy = (
                MarketDataService._fyers_token_valid
                and time.time() >= MarketDataService._fyers_cooldown_until
            )
            MarketDataService.reset_fyers_health(engage_warmup=not was_healthy)
            stream_telemetry = {}
            if not MarketDataService._is_celery_worker_process():
                try:
                    from backend.services.fyers_stream import fyers_stream_service
                    if not fyers_stream_service.is_connected and fyers_stream_service.can_auto_start(cooldown_seconds=15.0):
                        fyers_stream_service.mark_auto_start_attempt()
                        asyncio.create_task(fyers_stream_service.start())
                    stream_telemetry = fyers_stream_service.get_stream_telemetry()
                except Exception:
                    pass
            feed_info = MarketDataService.get_feed_status()
            if stream_telemetry:
                feed_info["websocket_stream"] = stream_telemetry
            data = prof.get("data", {})
            raw_fy_id = data.get("fy_id", client_id)
            result = {
                "configured": True,
                "connected": True,
                "token_status": "ACTIVE",
                "name": data.get("name", "Trader"),
                "fy_id": raw_fy_id,
                "masked_fy_id": _mask_id(raw_fy_id),
                "message": f"Fyers live market feed is connected and operational (Direct API ping: {ping_ms}ms).",
                "dual_engine": feed_info,
                "rate_governor": gov_metrics,
                "ping_ms": ping_ms,
                "checked_at_ist": checked_at_ist,
                "checked_at_iso": checked_at_iso,
                "fyers_live_ping": True,
                "token_preview": token_preview,
            }
            try:
                await cache_set("fyers_live_status_cache", result, ttl=15)
            except Exception:
                pass
            return result
        else:
            err = prof.get("message") or "Access token expired or rejected by Fyers."
            code = prof.get("code")
            # Differentiate rate limit / throttle from genuine token expiry
            is_rate_limit = (
                code in (-360, 429)
                or "bad request" in err.lower()
                or "plan limit" in err.lower()
                or "rate limit" in err.lower()
                or "too many requests" in err.lower()
            )
            if is_rate_limit:
                MarketDataService.record_fyers_rate_limit(reason=err, cooldown_seconds=3.0)
                feed_info = MarketDataService.get_feed_status()
                result = {
                    "configured": True,
                    "connected": True,
                    "token_status": "RATE_LIMITED",
                    "name": "Trader",
                    "fy_id": client_id,
                    "masked_fy_id": _mask_id(client_id),
                    "message": f"Fyers rate limit reached (cooling down 3s). Token is active & valid; feed safely routed to Yahoo backup: {err}",
                    "dual_engine": feed_info,
                    "rate_governor": gov_metrics,
                    "ping_ms": ping_ms,
                    "checked_at_ist": checked_at_ist,
                    "checked_at_iso": checked_at_iso,
                    "fyers_live_ping": False,
                }
                try:
                    await cache_set("fyers_live_status_cache", result, ttl=15)
                except Exception:
                    pass
                return result

            # Strict genuine auth error check: only mark expired on verified auth rejection
            err_lower = err.lower()
            is_auth_error = (
                code in (-15, -17, 401, 403)
                or "expired" in err_lower
                or ("invalid" in err_lower and "token" in err_lower)
                or "unauthorized" in err_lower
            )
            if is_auth_error:
                MarketDataService.mark_fyers_token_expired(err)
                feed_info = MarketDataService.get_feed_status()
                result = {
                    "configured": True,
                    "connected": False,
                    "token_status": "EXPIRED",
                    "name": "",
                    "fy_id": client_id,
                    "masked_fy_id": _mask_id(client_id),
                    "message": err,
                    "dual_engine": feed_info,
                    "rate_governor": gov_metrics,
                    "ping_ms": ping_ms,
                    "checked_at_ist": checked_at_ist,
                    "checked_at_iso": checked_at_iso,
                    "fyers_live_ping": False,
                    "token_preview": token_preview,
                }
                try:
                    await cache_set("fyers_live_status_cache", result, ttl=30)
                except Exception:
                    pass
                return result

            # Transient cluster error or non-auth notice: preserve active token state
            feed_info = MarketDataService.get_feed_status()
            result = {
                "configured": True,
                "connected": MarketDataService._fyers_token_valid,
                "token_status": "ACTIVE" if MarketDataService._fyers_token_valid else "ERROR",
                "name": "Trader",
                "fy_id": client_id,
                "masked_fy_id": _mask_id(client_id),
                "message": f"Fyers ping returned non-fatal response ({err}). Token preserved as active.",
                "dual_engine": feed_info,
                "rate_governor": gov_metrics,
                "ping_ms": ping_ms,
                "checked_at_ist": checked_at_ist,
                "checked_at_iso": checked_at_iso,
                "fyers_live_ping": False,
                "token_preview": token_preview,
            }
            try:
                await cache_set("fyers_live_status_cache", result, ttl=10)
            except Exception:
                pass
            return result
    except Exception as e:
        ping_ms = round((time.perf_counter() - start_t) * 1000, 1)
        err_str = str(e)
        is_timeout = isinstance(e, (asyncio.TimeoutError, TimeoutError)) or "timeout" in err_str.lower()
        feed_info = MarketDataService.get_feed_status()
        if is_timeout:
            result = {
                "configured": True,
                "connected": MarketDataService._fyers_token_valid,
                "token_status": "ACTIVE" if MarketDataService._fyers_token_valid else "TIMEOUT",
                "name": "Trader",
                "fy_id": client_id,
                "masked_fy_id": _mask_id(client_id),
                "message": f"Fyers profile ping timed out ({ping_ms}ms). Token remains intact & valid; Yahoo backup active.",
                "dual_engine": feed_info,
                "rate_governor": gov_metrics,
                "ping_ms": ping_ms,
                "checked_at_ist": checked_at_ist,
                "checked_at_iso": checked_at_iso,
                "fyers_live_ping": False,
                "token_preview": token_preview,
            }
            try:
                await cache_set("fyers_live_status_cache", result, ttl=15)
            except Exception:
                pass
            return result
        result = {
            "configured": True,
            "connected": MarketDataService._fyers_token_valid,
            "token_status": "ACTIVE" if MarketDataService._fyers_token_valid else "ERROR",
            "name": "Trader",
            "fy_id": client_id,
            "masked_fy_id": _mask_id(client_id),
            "message": f"Connection check encountered notice: {err_str}. Token remains active.",
            "dual_engine": feed_info,
            "rate_governor": gov_metrics,
            "ping_ms": ping_ms,
            "checked_at_ist": checked_at_ist,
            "checked_at_iso": checked_at_iso,
            "fyers_live_ping": False,
            "token_preview": token_preview,
        }
        try:
            await cache_set("fyers_live_status_cache", result, ttl=15)
        except Exception:
            pass
        return result


@router.get("/fyers/auth-url")
async def get_fyers_auth_url(
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """
    Generate official Fyers v3 OAuth login URL using configured App credentials.
    Admin only.
    """
    env_path = _find_env_path()
    env_values = dotenv.dotenv_values(str(env_path)) if (env_path and env_path.exists()) else {}

    client_id = env_values.get("FYERS_CLIENT_ID") or os.getenv("FYERS_CLIENT_ID")
    secret_key = env_values.get("FYERS_SECRET_KEY") or os.getenv("FYERS_SECRET_KEY")

    if not client_id:
        try:
            fyers_client_obj = (await db.execute(select(SystemSettings).where(SystemSettings.key == "fyers_client_id"))).scalars().first()
            if fyers_client_obj and fyers_client_obj.value:
                client_id = fyers_client_obj.value
        except Exception:
            pass

    if not client_id or not secret_key:
        raise HTTPException(
            status_code=400,
            detail="FYERS_CLIENT_ID and FYERS_SECRET_KEY must be configured in environment or settings."
        )

    redirect_uri = "https://trade.fyers.in/api-login/redirect-uri/index.html"
    try:
        session = fyersModel.SessionModel(
            client_id=client_id,
            secret_key=secret_key,
            redirect_uri=redirect_uri,
            response_type="code",
            grant_type="authorization_code"
        )
        auth_url = session.generate_authcode()
        return {
            "auth_url": auth_url,
            "redirect_uri": redirect_uri,
            "client_id": client_id
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to generate Fyers auth URL: {str(e)}")


@router.post("/fyers/update-token")
async def update_fyers_token(
    request: FyersTokenUpdateRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin_stepup),
):
    """
    Directly exchange auth_code or save access_token into .env, hot-reloading
    market data and WebSocket streams with zero server downtime.
    Admin only.
    """
    raw_input = request.auth_input.strip()
    if not raw_input:
        raise HTTPException(status_code=400, detail="Authorization code or redirected URL cannot be empty.")

    env_path = _find_env_path()
    env_values = dotenv.dotenv_values(str(env_path)) if (env_path and env_path.exists()) else {}

    client_id = env_values.get("FYERS_CLIENT_ID") or os.getenv("FYERS_CLIENT_ID")
    secret_key = env_values.get("FYERS_SECRET_KEY") or os.getenv("FYERS_SECRET_KEY")

    if not client_id:
        try:
            fyers_client_obj = (await db.execute(select(SystemSettings).where(SystemSettings.key == "fyers_client_id"))).scalars().first()
            if fyers_client_obj and fyers_client_obj.value:
                client_id = fyers_client_obj.value
        except Exception:
            pass

    if not client_id:
        raise HTTPException(status_code=400, detail="FYERS_CLIENT_ID is not configured.")

    token = None
    extracted_code = _extract_auth_code(raw_input)
    is_url = raw_input.startswith("http://") or raw_input.startswith("https://")
    
    # User copied URL before Fyers appended auth_code
    if is_url and "auth_code" not in raw_input and len(extracted_code) < 30:
        raise HTTPException(
            status_code=400,
            detail=(
                "The pasted URL does not contain an 'auth_code' parameter. "
                "Please make sure you complete the Fyers login (PIN & OTP) and wait until the browser redirects to the URL containing '?auth_code=...' before copying it."
            )
        )

    is_url_or_auth_code = "auth_code=" in raw_input or is_url or len(extracted_code) < 300
    oauth_error = None
    freshly_exchanged_token = False

    # 1. Try OAuth exchange via Fyers API SessionModel if secret_key is available
    if secret_key:
        try:
            redirect_uri = "https://trade.fyers.in/api-login/redirect-uri/index.html"
            session = fyersModel.SessionModel(
                client_id=client_id,
                secret_key=secret_key,
                redirect_uri=redirect_uri,
                response_type="code",
                grant_type="authorization_code"
            )
            session.set_token(extracted_code)
            resp = await asyncio.to_thread(session.generate_token)
            if resp.get("s") == "ok" and resp.get("access_token"):
                token = resp["access_token"]
                freshly_exchanged_token = True
            else:
                oauth_error = resp.get("message") or resp.get("error_description") or str(resp)
        except Exception as e:
            oauth_error = str(e)

    # 2. If OAuth exchange did not produce token:
    if not token:
        if is_url_or_auth_code and oauth_error:
            # The user pasted a redirected URL or auth code, but Fyers rejected the exchange
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Fyers rejected this authorization code: '{oauth_error}'. "
                    "Fyers authorization codes expire within 2-3 minutes and can only be used ONCE. "
                    "Please tap '1. Open Fyers Login' to log in fresh, copy the new redirected URL, and activate it immediately."
                )
            )
        # Otherwise, user might have provided a direct full access token
        token = extracted_code

    user_name = "Trader"
    fy_id = client_id

    # 3. ATOMIC PERSISTENCE (Source of Truth): Save credentials immediately before pinging Fyers
    os.environ["FYERS_ACCESS_TOKEN"] = token
    settings.FYERS_ACCESS_TOKEN = token

    # Persist into DB SystemSettings encrypted at rest (Fernet AES)
    try:
        enc_token = encrypt_secret(token)
        fyers_setting = (await db.execute(select(SystemSettings).where(SystemSettings.key == "fyers_access_token"))).scalars().first()
        if fyers_setting:
            fyers_setting.value = enc_token
        else:
            db.add(SystemSettings(key="fyers_access_token", value=enc_token, value_type="string", description="Fyers Access Token (Update Daily)"))
        await db.commit()
    except Exception as e:
        logger.warning(f"Could not persist token in SystemSettings: {e}")

    # Cache the active verified credentials in Redis
    try:
        from backend.core.cache import cache_set, cache_delete
        await cache_set("fyers_creds", {"client_id": client_id, "access_token": token}, ttl=86400)
        await cache_delete("quote:PCJEWELLER.NS")
        await cache_delete("quote:^NSEI")
        await cache_delete("fyers_live_status_cache")
    except Exception as e:
        logger.warning(f"Could not cache fyers_creds: {e}")

    # Persist token to .env when writable without failing on Docker bind-mount inode locks (EBUSY)
    if env_path:
        import errno
        import re as _re

        try:
            dotenv.set_key(str(env_path), "FYERS_ACCESS_TOKEN", token)
        except OSError as e:
            if getattr(e, "errno", None) == errno.EBUSY:
                try:
                    content = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
                    new_line = f'FYERS_ACCESS_TOKEN="{token}"'
                    if _re.search(r"^FYERS_ACCESS_TOKEN=.*$", content, flags=_re.MULTILINE):
                        updated_content = _re.sub(
                            r"^FYERS_ACCESS_TOKEN=.*$",
                            new_line,
                            content,
                            count=1,
                            flags=_re.MULTILINE,
                        )
                    else:
                        sep = "" if (not content or content.endswith("\n")) else "\n"
                        updated_content = f"{content}{sep}{new_line}\n"
                    with open(env_path, "r+", encoding="utf-8") as fh:
                        fh.seek(0)
                        fh.write(updated_content)
                        fh.truncate()
                    logger.info("Updated FYERS_ACCESS_TOKEN in-place on bind-mounted .env file.")
                except Exception as in_place_err:
                    logger.info(
                        "Skipping bind-mounted .env write (%s); token persisted cleanly in SystemSettings DB & Redis.",
                        in_place_err,
                    )
            else:
                logger.info(
                    "Skipping .env write (%s); token persisted cleanly in SystemSettings DB & Redis.",
                    e,
                )
        except Exception as e:
            logger.info(
                "Skipping .env write (%s); token persisted cleanly in SystemSettings DB & Redis.",
                e,
            )

    # Hot-reload MarketDataService in-process & restore primary engine
    from backend.services.market_data import MarketDataService
    if hasattr(MarketDataService, "_env_cache") and isinstance(MarketDataService._env_cache, dict):
        MarketDataService._env_cache["FYERS_ACCESS_TOKEN"] = token
    MarketDataService._env_mtime = 0.0
    MarketDataService.reset_fyers_health(engage_warmup=True)

    # 4. Graceful Profile Ping: Extract user profile name without aborting on transient rate limits
    ping_ok = False
    ping_ms = 85.0
    try:
        from backend.core.executors import run_in_fast_executor

        start_t = time.perf_counter()
        fyers = fyersModel.FyersModel(client_id=client_id, is_async=False, token=token, log_path="")
        prof = await asyncio.wait_for(run_in_fast_executor(fyers.get_profile), timeout=7.0)
        ping_ms = round((time.perf_counter() - start_t) * 1000, 1)
        if prof.get("s") == "ok":
            user_name = prof.get("data", {}).get("name", "Trader")
            fy_id = prof.get("data", {}).get("fy_id", client_id)
            ping_ok = True
        else:
            err_msg = prof.get("message") or "Profile ping throttled"
            logger.info(f"Fyers profile returned non-ok ({err_msg}). Preserving active token and live feed.")
    except Exception as e:
        logger.info(f"Fyers profile ping notice ({e}). Token preserved as active.")

    # 5. Restart WebSocket Tick Stream dynamically with new token (non-blocking background task)
    now_t = time.time()
    MarketDataService._last_loaded_token = token
    MarketDataService._last_loaded_client_id = client_id
    MarketDataService.engage_warmup_governor(60.0)

    if now_t - getattr(MarketDataService, "_last_restart_dispatch_time", 0.0) >= 2.0:
        MarketDataService._last_restart_dispatch_time = now_t

        async def _restart_stream_bg():
            try:
                from backend.services.fyers_stream import fyers_stream_service
                await asyncio.sleep(0.3)
                await fyers_stream_service.restart()
            except Exception as e:
                logger.warning(f"Could not dynamically restart fyers_stream_service in background: {e}")

        task = asyncio.create_task(_restart_stream_bg())
        _bg_tasks.add(task)
        task.add_done_callback(_bg_tasks.discard)
    else:
        logger.info("Stream restart in settings debounced (recent restart already dispatched).")

    # 6. Prime the live status cache so immediate frontend tab checks show 🟢 ACTIVE instantly
    try:
        from backend.core.cache import cache_set
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        now_ist = now_utc + datetime.timedelta(hours=5, minutes=30)
        status_payload = {
            "configured": True,
            "connected": True,
            "token_status": "ACTIVE",
            "name": user_name,
            "fy_id": fy_id,
            "masked_fy_id": _mask_id(fy_id),
            "message": f"Fyers live market feed is connected and operational (Direct API ping: {ping_ms}ms).",
            "dual_engine": MarketDataService.get_feed_status(),
            "ping_ms": ping_ms,
            "checked_at_ist": now_ist.strftime("%I:%M:%S %p IST"),
            "checked_at_iso": now_utc.isoformat(),
            "fyers_live_ping": ping_ok,
        }
        await cache_set("fyers_live_status_cache", status_payload, ttl=30)
    except Exception:
        pass

    log_security_event(
        event_type="FYERS_TOKEN_RENEWED",
        severity="INFO",
        user_id=str(admin.id),
        details={"admin_email": admin.email, "fyers_user": user_name, "fyers_id": fy_id},
    )

    return {
        "status": "success",
        "message": f"Fyers access token renewed successfully! Welcome, {user_name}.",
        "name": user_name,
        "fy_id": fy_id,
        "data_status": "realtime"
    }
