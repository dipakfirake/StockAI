"""
Real-time tick streaming service utilizing Fyers Data Socket (WebSocket V3).

Connects to Fyers HSM WebSocket cluster for zero-rate-limit, push-driven
market updates. Ticks are ingested, stored in Redis, and broadcast to
connected React clients in real time (<100ms latency).
"""

import asyncio
import os
import sys
import time
import types
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Optional, Set, Dict, List, Any

# Ensure pkg_resources compatibility on modern Python (3.11+ / 3.12+)
if "pkg_resources" not in sys.modules:
    try:
        import pkg_resources  # noqa: F401
    except ImportError:
        pkg_mod = types.ModuleType("pkg_resources")

        def _res_filename(pkg: str, res: str) -> str:
            import importlib.util
            spec = importlib.util.find_spec(pkg)
            if spec and spec.submodule_search_locations:
                return os.path.join(list(spec.submodule_search_locations)[0], res)
            return os.path.join(os.path.dirname(__file__), res)

        pkg_mod.resource_filename = _res_filename
        sys.modules["pkg_resources"] = pkg_mod

from backend.core.logging_config import get_logger
from backend.core.config import settings

logger = get_logger(__name__)

# Cache helpers — imported at module level so they can be mocked in tests
try:
    from backend.core.cache import cache_get, cache_set  # noqa: F401
except Exception:  # pragma: no cover
    async def cache_get(key: str):  # type: ignore[misc]
        return None
    async def cache_set(key: str, value, ttl: int = 60) -> None:  # type: ignore[misc]
        pass

# FyersDataSocket import with graceful fallback
try:
    from fyers_apiv3.FyersWebsocket import data_ws
    FyersDataSocket = data_ws.FyersDataSocket
except Exception as e:
    data_ws = None
    FyersDataSocket = None
    logger.warning(f"FyersDataSocket import failed or not available: {e}")

# In-memory fast cache for resolved HSM tokens: {fyers_symbol: {"fyToken": ..., "symbol": ...}}
_HSM_TOKEN_MEMORY_CACHE: Dict[str, dict] = {}

# In-memory quote & live 5-level depth caches populated on every WS tick (zero Redis overhead)
_MEMORY_QUOTES: Dict[str, dict] = {}
_MEMORY_QUOTE_TIMES: Dict[str, float] = {}
_MEMORY_DEPTH: Dict[str, dict] = {}
_MEMORY_DEPTH_TIMES: Dict[str, float] = {}
_LAST_REDIS_QUOTE_SYNC: Dict[str, float] = {}
_REFERENCE_PRICES: Dict[str, float] = {}
MAX_WS_SUBSCRIPTIONS = 80


def get_fresh_memory_depth(symbol: str, max_age_seconds: float = 5.0) -> Optional[dict]:
    """Return in-memory live WebSocket 5-level DepthUpdate snapshot if still fresh (`U-185`)."""
    raw = str(symbol or "").strip()
    upper = raw.upper()
    candidates = [raw, upper, upper.replace(".NS", "").replace(".BO", "").replace("^", "")]
    for key in candidates:
        snap = _MEMORY_DEPTH.get(key)
        if snap and (snap.get("bids") or snap.get("asks")):
            ts_mono = _MEMORY_DEPTH_TIMES.get(key)
            if ts_mono is None or (time.monotonic() - ts_mono) <= max_age_seconds:
                return snap
    return None


def seed_reference_price(symbol: str, price: float) -> None:
    """Record a clean baseline price (e.g. from verified REST/candles) for WS outlier defense."""
    try:
        p = float(price or 0.0)
        if symbol and p > 0:
            _REFERENCE_PRICES[str(symbol).strip().upper()] = p
    except Exception:
        pass


def _clear_fyers_socket_topic_state(sock: Any) -> None:
    """
    Reset FyersDataSocket internal topic_id lookup tables on connect/reconnect.
    Prevents recycled HSM topic_ids after reconnect from mapping index packets
    (e.g. Nifty Bank / Sensex) onto equity entries in self.scrips_sym/self.resp.
    """
    if sock is None:
        return
    for attr in ("scrips_sym", "index_sym", "dp_sym", "resp", "symbol_token", "literesp"):
        tbl = getattr(sock, attr, None)
        if isinstance(tbl, dict):
            tbl.clear()


def get_fresh_memory_quote(symbol: str, max_age_seconds: float = 5.0) -> Optional[dict]:
    """Return an in-memory streaming quote only if still fresh (or legacy test-injected without timestamp)."""
    q = _MEMORY_QUOTES.get(symbol)
    if not q or q.get("price", 0) <= 0:
        return None
    ts_mono = _MEMORY_QUOTE_TIMES.get(symbol)
    if ts_mono is not None and (time.monotonic() - ts_mono) > max_age_seconds:
        return None
    return q


def _patch_fyers_symbol_conversion():
    """
    Patches SymbolConversion.symbol_to_hsmtoken in fyers_apiv3 to:
    1. Check local in-memory cache to eliminate redundant HTTP calls.
    2. Add strict 3.0s timeout to requests.get so it never freezes worker threads.
    3. Pass correct Authorization and version headers.
    4. Handle network and timeout errors gracefully without raising unhandled exceptions.
    """
    if data_ws is None or not hasattr(data_ws, "SymbolConversion"):
        return

    if getattr(data_ws.SymbolConversion, "_is_stockai_patched", False):
        return

    import json
    import urllib.parse
    import requests

    original_method = getattr(data_ws.SymbolConversion, "symbol_to_hsmtoken", None)

    # Load mapper once
    try:
        if "pkg_resources" in sys.modules:
            file_path = sys.modules["pkg_resources"].resource_filename('fyers_apiv3.FyersWebsocket', 'map.json')
        else:
            file_path = os.path.join(os.path.dirname(data_ws.__file__), 'map.json')
        with open(file_path, "r") as f:
            mapper = json.load(f)
        index_dict = mapper.get("index_dict", {})
        exch_seg_dict = mapper.get("exch_seg_dict", {})
    except Exception as e:
        logger.warning(f"Could not load Fyers map.json for symbol conversion: {e}")
        index_dict = {}
        exch_seg_dict = {}

    def patched_symbol_to_hsmtoken(self, symbols: list):
        if not symbols:
            return ({}, [], False, "")

        try:
            # Check which symbols need network resolution
            uncached = [s for s in symbols if s not in _HSM_TOKEN_MEMORY_CACHE]

            if uncached:
                symbols_query = ",".join(uncached)
                data = {"symbols": symbols_query}
                url_params = urllib.parse.urlencode(data)
                URL = self.quotes_url + "?" + url_params

                auth_header = self.access_token
                try:
                    stream_inst = FyersStreamService.get_instance()
                    if stream_inst._client_id and stream_inst._access_token:
                        auth_header = f"{stream_inst._client_id}:{stream_inst._access_token}"
                except Exception:
                    pass

                headers = {
                    "Authorization": auth_header,
                    "Content-Type": "application/json",
                    "version": "3",
                }

                try:
                    response = requests.get(url=URL, headers=headers, timeout=3.0)
                    quote_data = response.json()
                    if "d" in quote_data:
                        for item in quote_data["d"]:
                            if item.get("s") == "ok" and "v" in item:
                                sym_name = item["v"].get("symbol")
                                if sym_name:
                                    _HSM_TOKEN_MEMORY_CACHE[sym_name] = item["v"]
                except Exception as err:
                    logger.warning(f"Fyers HSM token HTTP lookup notice (3.0s guard): {err}")

            # Reconstruct mapping using cached and newly fetched tokens
            datadict = {}
            wrong_symbol = []
            dp_index_flag = False

            for s in symbols:
                val = _HSM_TOKEN_MEMORY_CACHE.get(s)
                if not val or "fyToken" not in val:
                    wrong_symbol.append(s)
                    continue

                fy_token = str(val["fyToken"])
                sym = val.get("symbol", s)
                key = fy_token[:4]
                if key not in exch_seg_dict:
                    wrong_symbol.append(sym)
                    continue

                segment = exch_seg_dict[key]
                parts = sym.split("-")
                update_dict = True

                if len(parts) > 1 and parts[-1] == "INDEX" and self.data_type != "DepthUpdate":
                    if sym in index_dict:
                        ex_token = index_dict[sym]
                    else:
                        ex_token = sym.split(":")[1].split("-")[0] if ":" in sym else sym
                    sub_symbol = f"if|{segment}|{ex_token}"
                elif self.data_type == "DepthUpdate" and parts[-1] != "INDEX":
                    ex_token = fy_token[10:]
                    sub_symbol = f"dp|{segment}|{ex_token}"
                elif self.data_type == "SymbolUpdate":
                    ex_token = fy_token[10:]
                    sub_symbol = f"sf|{segment}|{ex_token}"
                elif self.data_type == "DepthUpdate" and parts[-1] == "INDEX":
                    update_dict = False
                    dp_index_flag = True
                else:
                    sub_symbol = f"sf|{segment}|{fy_token[10:]}"

                if update_dict:
                    datadict[sub_symbol] = sym

            return (datadict, wrong_symbol, dp_index_flag, "")
        except Exception as e:
            logger.warning(f"Error in patched symbol_to_hsmtoken: {e}")
            if original_method:
                try:
                    return original_method(self, symbols)
                except Exception:
                    pass
            return ({}, symbols, False, "")

    data_ws.SymbolConversion.symbol_to_hsmtoken = patched_symbol_to_hsmtoken
    data_ws.SymbolConversion._is_stockai_patched = True
    logger.info("StockAI non-blocking guarded patch applied to Fyers SymbolConversion.symbol_to_hsmtoken.")


if FyersDataSocket is not None:
    try:
        _patch_fyers_symbol_conversion()
    except Exception as _patch_err:
        logger.warning(f"Could not apply Fyers symbol conversion patch: {_patch_err}")


def _patch_fyers_data_ws_topic_isolation():
    """
    Hardens fyers_apiv3.FyersWebsocket.data_ws.FyersDataSocket against HSM topic_id
    collisions across auto-reconnects by clearing stale topic lookup tables whenever a
    socket opens or closes.
    """
    if FyersDataSocket is None or getattr(FyersDataSocket, "_is_stockai_topic_patched", False):
        return

    orig_on_open = getattr(FyersDataSocket, "_FyersDataSocket__on_open", None)
    orig_on_close = getattr(FyersDataSocket, "_FyersDataSocket__on_close", None)

    if callable(orig_on_open):
        def _guarded_ws_on_open(self, ws):
            _clear_fyers_socket_topic_state(self)
            return orig_on_open(self, ws)
        setattr(FyersDataSocket, "_FyersDataSocket__on_open", _guarded_ws_on_open)

    if callable(orig_on_close):
        def _guarded_ws_on_close(self, ws, close_code, close_reason):
            _clear_fyers_socket_topic_state(self)
            return orig_on_close(self, ws, close_code, close_reason)
        setattr(FyersDataSocket, "_FyersDataSocket__on_close", _guarded_ws_on_close)

    FyersDataSocket._is_stockai_topic_patched = True
    logger.info("StockAI topic_id reconnect isolation patch applied to FyersDataSocket.")


if FyersDataSocket is not None:
    try:
        _patch_fyers_data_ws_topic_isolation()
    except Exception as _topic_patch_err:
        logger.warning(f"Could not apply FyersDataSocket topic isolation patch: {_topic_patch_err}")



class FyersStreamService:
    """
    Singleton service managing the background Fyers WebSocket tick stream.
    """
    _instance: Optional["FyersStreamService"] = None

    def __init__(self):
        self._socket: Any = None
        self._is_connected: bool = False
        self._is_running: bool = False
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._subscribed_symbols: Set[str] = set()
        self._sub_lru: "OrderedDict[str, float]" = OrderedDict()
        self._active_depth_symbol: Optional[str] = None
        self._symbol_map: Dict[str, str] = {}  # Fyers symbol -> Target symbol (e.g. NSE:RELIANCE-EQ -> RELIANCE.NS)
        self.__lock: Optional[asyncio.Lock] = None
        self.__lock_loop: Optional[asyncio.AbstractEventLoop] = None
        self.__lifecycle_lock: Optional[asyncio.Lock] = None
        self.__lifecycle_lock_loop: Optional[asyncio.AbstractEventLoop] = None
        self._client_id: Optional[str] = None
        self._access_token: Optional[str] = None
        self._invalid_symbols: Set[str] = set()
        self._connected_at: float = 0.0
        self._last_tick_at: float = 0.0
        self._last_auto_start_attempt: float = 0.0
        self._last_stalled_restart_at: float = 0.0
        self._last_error: str = ""

        # Pre-seed default core indices and high-activity equity symbols
        self._default_indices = [
            "NSE:NIFTY50-INDEX",
            "NSE:NIFTYBANK-INDEX",
            "BSE:SENSEX-INDEX",
            "NSE:INDIAVIX-INDEX",
            "NSE:NIFTYIT-INDEX",
            "NSE:NIFTYMIDCAP50-INDEX",
            "NSE:PCJEWELLER-EQ",
            "NSE:RELIANCE-EQ",
            "NSE:HDFCBANK-EQ",
            "NSE:INFY-EQ",
            "NSE:TCS-EQ",
            "NSE:ICICIBANK-EQ",
            "NSE:SBIN-EQ",
            "NSE:KOTAKBANK-EQ",
            "NSE:BHARTIARTL-EQ",
            "NSE:ITC-EQ",
        ]
        for fyers_sym in self._default_indices:
            self._subscribed_symbols.add(fyers_sym)
            self._sub_lru[fyers_sym] = time.monotonic()

    @property
    def _lifecycle_lock(self) -> asyncio.Lock:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if self.__lifecycle_lock is None or (loop is not None and self.__lifecycle_lock_loop is not loop):
            self.__lifecycle_lock = asyncio.Lock()
            self.__lifecycle_lock_loop = loop
        return self.__lifecycle_lock

    @_lifecycle_lock.setter
    def _lifecycle_lock(self, val: Any) -> None:
        self.__lifecycle_lock = val
        try:
            self.__lifecycle_lock_loop = asyncio.get_running_loop()
        except RuntimeError:
            self.__lifecycle_lock_loop = None

    @property
    def _lock(self) -> asyncio.Lock:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if self.__lock is None or (loop is not None and self.__lock_loop is not loop):
            self.__lock = asyncio.Lock()
            self.__lock_loop = loop
        return self.__lock

    @_lock.setter
    def _lock(self, val: Any) -> None:
        self.__lock = val
        try:
            self.__lock_loop = asyncio.get_running_loop()
        except RuntimeError:
            self.__lock_loop = None

    @classmethod
    def get_instance(cls) -> "FyersStreamService":
        if cls._instance is None:
            cls._instance = FyersStreamService()
        return cls._instance

    @property
    def is_connected(self) -> bool:
        """Returns True if the Fyers WebSocket connection is live and streaming."""
        if not self._is_connected or self._socket is None:
            return False
        try:
            return bool(self._socket.is_connected())
        except Exception:
            return self._is_connected

    @property
    def is_running(self) -> bool:
        """Returns True if the Fyers WebSocket stream runner is active."""
        return self._is_running

    def is_stream_stalled(self, max_idle_seconds: float = 15.0) -> bool:
        """True only when a live connected socket has produced zero ticks beyond max_idle_seconds during market hours."""
        if not self.is_connected or self._socket is None or self._connected_at <= 0 or not self._subscribed_symbols:
            return False
        from backend.core.market_hours import is_indian_market_open
        if not is_indian_market_open():
            return False
        newest_activity = max(self._connected_at, self._last_tick_at)
        return (time.monotonic() - newest_activity) > max_idle_seconds

    def can_auto_start(self, cooldown_seconds: float = 30.0) -> bool:
        return (time.monotonic() - self._last_auto_start_attempt) >= cooldown_seconds

    def mark_auto_start_attempt(self) -> None:
        self._last_auto_start_attempt = time.monotonic()

    def can_restart_stalled(self, cooldown_seconds: float = 60.0) -> bool:
        return (time.monotonic() - self._last_stalled_restart_at) >= cooldown_seconds

    def mark_stalled_restart_attempt(self) -> None:
        self._last_stalled_restart_at = time.monotonic()

    def get_stream_telemetry(self) -> dict:
        last_tick_age_s = round(time.monotonic() - self._last_tick_at, 1) if self._last_tick_at > 0 else None
        return {
            "stream_connected": self.is_connected,
            "stream_running": self._is_running,
            "subscribed_count": len(self._subscribed_symbols),
            "invalid_symbols_count": len(self._invalid_symbols),
            "last_tick_age_s": last_tick_age_s,
            "stream_stalled": self.is_stream_stalled(),
            "last_error": self._last_error,
        }

    async def start(self) -> bool:
        """
        Acquires lifecycle lock and initializes credentials and background connection.
        Guarantees non-blocking execution via asyncio.to_thread with 3.0s timeout.
        Returns True if connected, or False if credentials unavailable or connection failed.
        """
        async with self._lifecycle_lock:
            return await self._start_internal()

    async def _start_internal(self) -> bool:
        if FyersDataSocket is None:
            logger.info("FyersDataSocket library unavailable. Operating in autonomous polling mode.")
            return False

        if self.is_connected:
            return True

        self._loop = asyncio.get_running_loop()

        # Discover credentials cleanly: Redis -> DB SystemSettings (decrypt) -> dynamic env -> static settings
        from backend.services.market_data import MarketDataService
        from backend.core.encryption import decrypt_secret, is_encrypted_secret

        client_id = None
        access_token = None

        def _unwrap_cred(raw_val: Any) -> str:
            text = str(raw_val or "").strip()
            if not text:
                return ""
            if is_encrypted_secret(text):
                return decrypt_secret(text).strip()
            return text

        # Priority 1: Check Redis cache ('fyers_creds') first to avoid Neon DB latency on boot
        try:
            cached_creds = await asyncio.wait_for(cache_get("fyers_creds"), timeout=0.8)
            if cached_creds and isinstance(cached_creds, dict):
                c_cid = _unwrap_cred(cached_creds.get("client_id"))
                c_tok = _unwrap_cred(cached_creds.get("access_token"))
                if len(c_cid) > 3:
                    client_id = c_cid
                if len(c_tok) > 10:
                    access_token = c_tok
        except Exception:
            pass

        # Priority 2: Fallback to PostgreSQL SystemSettings (decrypting enc:v1: secrets)
        if not access_token or not client_id:
            try:
                from backend.core.database import AsyncSessionLocal
                from backend.models.settings import SystemSettings
                from sqlalchemy import select

                async def _load_db_creds():
                    db = AsyncSessionLocal()
                    try:
                        c_obj = (await db.execute(select(SystemSettings).where(SystemSettings.key == "fyers_client_id"))).scalar_one_or_none()
                        t_obj = (await db.execute(select(SystemSettings).where(SystemSettings.key == "fyers_access_token"))).scalar_one_or_none()
                        db_cid = _unwrap_cred(c_obj.value) if c_obj and c_obj.value else ""
                        db_tok = _unwrap_cred(t_obj.value) if t_obj and t_obj.value else ""
                        return db_cid, db_tok
                    finally:
                        await asyncio.shield(db.close())

                db_cid, db_tok = await asyncio.wait_for(_load_db_creds(), timeout=1.2)
                if not client_id and len(db_cid) > 3:
                    client_id = db_cid
                if not access_token and len(db_tok) > 10:
                    access_token = db_tok
            except Exception as e:
                logger.debug(f"Database settings query skipped: {e}")

        # Priority 3: Check environment dynamic cache and startup settings only if DB/Redis missed
        if hasattr(MarketDataService, "_env_cache") and MarketDataService._env_cache:
            if not client_id and MarketDataService._env_cache.get("FYERS_CLIENT_ID"):
                client_id = str(MarketDataService._env_cache["FYERS_CLIENT_ID"]).strip()
            if not access_token and MarketDataService._env_cache.get("FYERS_ACCESS_TOKEN"):
                access_token = str(MarketDataService._env_cache["FYERS_ACCESS_TOKEN"]).strip()

        if not client_id:
            client_id = settings.FYERS_CLIENT_ID
        if not access_token:
            access_token = settings.FYERS_ACCESS_TOKEN

        if not client_id or not access_token:
            logger.info("Fyers WebSocket stream not started: credentials not configured. Operating in autonomous polling fallback mode.")
            return False

        # Clean tokens and refresh Redis credential cache if DB succeeded while Redis missed
        client_id = str(client_id).strip()
        access_token = _unwrap_cred(access_token)
        if not client_id or not access_token:
            return False
        self._client_id = client_id
        self._access_token = access_token

        # Fyers requires 'client_id:access_token' or 'access_token' format
        formatted_token = f"{client_id}:{access_token}" if ":" not in access_token else access_token

        try:
            logger.info("Initializing Fyers Data Socket (WebSocket V3) real-time tick stream...")
            self._socket = FyersDataSocket(
                access_token=formatted_token,
                log_path=None,
                litemode=False,        # Full Mode for tick accuracy, OHLC, volume, and exact price changes
                write_to_file=False,
                reconnect=True,
                on_connect=self._on_open,
                on_close=self._on_close,
                on_error=self._on_error,
                on_message=self._on_tick
            )
            # Offload socket connect to worker thread guarded by 8.0s timeout (connect() sleeps 2.0s internally)
            if hasattr(self._socket, "connect"):
                from backend.core.executors import run_in_fast_executor
                await asyncio.wait_for(
                    run_in_fast_executor(self._socket.connect),
                    timeout=8.0
                )
            self._is_running = True
            logger.info("Fyers Data Socket initialization dispatched.")
            return True
        except asyncio.TimeoutError:
            logger.warning("Fyers Data Socket connect timed out after 8.0s. Falling back to autonomous polling mode.")
            self._is_connected = False
            self._is_running = False
            self._last_error = "connect timeout (8.0s)"
            return False
        except Exception as err:
            logger.warning(f"Fyers Data Socket connection failed: {err}. Falling back to 1-second poller.")
            self._is_connected = False
            self._is_running = False
            self._last_error = str(err)[:200]
            return False

    def _on_open(self) -> None:
        """Callback when Fyers WebSocket handshake completes."""
        self._is_connected = True
        self._connected_at = time.monotonic()
        self._last_error = ""
        logger.info("Fyers Data Socket CONNECTED successfully. Restoring primary feed status and subscribing to active market symbols...")
        try:
            from backend.services.market_data import MarketDataService
            MarketDataService.reset_fyers_health()
        except Exception as e:
            logger.error(f"Error restoring primary feed health on Fyers open: {e}")

        try:
            _clear_fyers_socket_topic_state(self._socket)
            # Include near-month & next-month NIFTY/BANKNIFTY futures (<=8 reserved slots inside 80-symbol cap)
            try:
                for fut_sym in self.build_near_next_futures_symbols():
                    if (
                        fut_sym not in self._invalid_symbols
                        and fut_sym not in MarketDataService._invalid_fyers_symbols
                        and len(self._subscribed_symbols) < MAX_WS_SUBSCRIPTIONS
                    ):
                        self._subscribed_symbols.add(fut_sym)
            except Exception as fut_err:
                logger.debug(f"Could not build near/next index futures WS list: {fut_err}")

            # Prepare symbol mappings
            for f_sym in list(self._subscribed_symbols):
                self._symbol_map[f_sym] = self._to_cache_symbol(f_sym)

            # Schedule chunked non-blocking subscription onto the running event loop
            symbols_list = list(self._subscribed_symbols)
            if self._socket and symbols_list:
                if self._loop and self._loop.is_running():
                    asyncio.run_coroutine_threadsafe(
                        self._subscribe_chunks(symbols_list),
                        self._loop
                    )
                else:
                    for i in range(0, len(symbols_list), 20):
                        chunk = symbols_list[i : i + 20]
                        if hasattr(self._socket, "subscribe"):
                            self._socket.subscribe(symbols=chunk, data_type="SymbolUpdate")
                    logger.info(f"Fyers WebSocket subscribed to {len(symbols_list)} symbols: {symbols_list[:5]}...")
        except Exception as e:
            logger.error(f"Error subscribing symbols on Fyers open: {e}")

    def _handle_invalid_symbol_message(self, message: Any) -> bool:
        """
        Handle Fyers -300 invalid-symbol subscription errors cleanly without expiring
        the valid broker token. Prunes rejected symbols (e.g. delisted/renamed tickers
        like NSE:TATAMOTORS-EQ) from future WebSocket/REST bulk batches.
        """
        is_symbol_err = False
        bad_syms: list[str] = []
        if isinstance(message, dict):
            code = message.get("code")
            msg_low = str(message.get("message", "")).lower()
            if isinstance(message.get("invalid_symbols"), list):
                bad_syms = [str(s).strip() for s in message["invalid_symbols"] if s]
            if code == -300 and (bad_syms or "valid symbol" in msg_low or message.get("type") == "sub"):
                is_symbol_err = True
            elif bad_syms or "provide a valid symbol" in msg_low:
                is_symbol_err = True
        else:
            msg_low = str(message).lower()
            if "invalid_symbols" in msg_low or "provide a valid symbol" in msg_low:
                is_symbol_err = True

        if not is_symbol_err:
            return False

        for bad in bad_syms:
            self._invalid_symbols.add(bad)
            self._subscribed_symbols.discard(bad)
        if bad_syms:
            try:
                from backend.services.market_data import MarketDataService
                for bad in bad_syms:
                    MarketDataService._invalid_fyers_symbols.add(bad)
            except Exception:
                pass
        logger.warning(
            f"Fyers WebSocket rejected invalid symbol(s) {bad_syms or message} — pruned from stream; keeping active Fyers token valid."
        )
        return True

    def _on_close(self, message: Any) -> None:
        """Callback when Fyers WebSocket closes."""
        self._is_connected = False
        self._connected_at = 0.0
        self._last_error = str(message)[:200]
        logger.warning(f"Fyers Data Socket closed: {message}")
        if self._handle_invalid_symbol_message(message):
            return
        try:
            from backend.services.market_data import MarketDataService
            msg_str = str(message).lower()
            if "token" in msg_str or "auth" in msg_str or "expire" in msg_str or "unauthorized" in msg_str:
                MarketDataService.mark_fyers_token_expired(f"WebSocket closed: {message}")
        except Exception:
            pass

    def _on_error(self, message: Any) -> None:
        """Callback when Fyers WebSocket encounters an error."""
        self._last_error = str(message)[:200]
        if self._handle_invalid_symbol_message(message):
            return
        try:
            from backend.services.market_data import MarketDataService
            msg_str = str(message).lower()
            is_auth_err = (
                (isinstance(message, dict) and message.get("code") in (-99, -15, -16, -17))
                or "token" in msg_str
                or "auth" in msg_str
                or "expire" in msg_str
                or "unauthorized" in msg_str
            )
            if is_auth_err:
                was_valid = MarketDataService._fyers_token_valid
                if was_valid:
                    logger.warning(f"Fyers Data Socket error: {message}")
                else:
                    logger.debug(f"Fyers Data Socket error (already failed over): {message}")
                MarketDataService.mark_fyers_token_expired(f"WebSocket error: {message}")
                # Halt Fyers SDK reconnect thread spam cleanly until a new token arrives
                self._is_connected = False
                self._is_running = False
                if self._loop and self._loop.is_running():
                    try:
                        try:
                            cur_loop = asyncio.get_running_loop()
                        except RuntimeError:
                            cur_loop = None
                        if cur_loop is self._loop:
                            self._loop.create_task(self.stop())
                        else:
                            asyncio.run_coroutine_threadsafe(self.stop(), self._loop)
                    except Exception:
                        pass
                return
        except Exception:
            pass
        logger.warning(f"Fyers Data Socket error: {message}")

    def _on_tick(self, message: dict) -> None:
        """
        High-throughput callback executing on Fyers worker thread when a tick arrives.
        Parses tick and dispatches to FastAPI WebSocket clients.
        """
        try:
            if not isinstance(message, dict):
                return

            fyers_sym = message.get("symbol")
            if not fyers_sym:
                return

            from backend.services.market_data import MarketDataService
            from backend.services.expiry_calendar import is_fno_contract_token

            now_mono = time.monotonic()
            if fyers_sym in getattr(self, "_sub_lru", {}):
                self._sub_lru[fyers_sym] = now_mono
                self._sub_lru.move_to_end(fyers_sym)

            # Resolve mapped symbol cleanly (preserving F&O contract suffixes instead of mangling to .NS)
            fyers_upper = str(fyers_sym).strip().upper()
            is_fo_contract = is_fno_contract_token(fyers_upper)
            target_symbol = (
                self._symbol_map.get(fyers_sym)
                or (fyers_upper if is_fo_contract else MarketDataService._normalise_yf_symbol(fyers_sym))
            )
            clean_symbol = target_symbol.replace(".NS", "").replace(".BO", "").replace("^", "").strip().upper()

            # Parse DepthUpdate ladder when present (may arrive independently of SymbolUpdate ltp)
            raw_bids = message.get("bids")
            raw_asks = message.get("asks") if isinstance(message.get("asks"), list) else message.get("ask")
            packet_obi: Optional[float] = None
            if isinstance(raw_bids, list) and isinstance(raw_asks, list) and (raw_bids or raw_asks):
                parsed_bids = [
                    {
                        "price": round(float(b.get("price", 0.0) or 0.0), 2),
                        "quantity": int(b.get("volume", b.get("qty", 0)) or 0),
                        "orders": int(b.get("ord", b.get("order", 1)) or 1),
                    }
                    for b in raw_bids[:5]
                    if isinstance(b, dict) and float(b.get("price", 0.0) or 0.0) > 0
                ]
                parsed_asks = [
                    {
                        "price": round(float(a.get("price", 0.0) or 0.0), 2),
                        "quantity": int(a.get("volume", a.get("qty", 0)) or 0),
                        "orders": int(a.get("ord", a.get("order", 1)) or 1),
                    }
                    for a in raw_asks[:5]
                    if isinstance(a, dict) and float(a.get("price", 0.0) or 0.0) > 0
                ]
                if parsed_bids or parsed_asks:
                    tot_b = sum(x["quantity"] for x in parsed_bids)
                    tot_a = sum(x["quantity"] for x in parsed_asks)
                    tot_q = max(1, tot_b + tot_a)
                    packet_obi = round((tot_b - tot_a) / tot_q, 4)
                    b0_p = parsed_bids[0]["price"] if parsed_bids else 0.0
                    b0_q = parsed_bids[0]["quantity"] if parsed_bids else 0
                    a0_p = parsed_asks[0]["price"] if parsed_asks else 0.0
                    a0_q = parsed_asks[0]["quantity"] if parsed_asks else 0
                    micro_p = round(((b0_p * a0_q + a0_p * b0_q) / max(1, b0_q + a0_q)), 2) if (b0_p > 0 and a0_p > 0) else (b0_p or a0_p)
                    depth_snap = {
                        "bids": parsed_bids,
                        "asks": parsed_asks,
                        "total_buy_qty": tot_b,
                        "total_sell_qty": tot_a,
                        "obi": packet_obi,
                        "micro_price": micro_p,
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    }
                    for dk in (target_symbol, fyers_sym, clean_symbol):
                        _MEMORY_DEPTH[dk] = depth_snap
                        _MEMORY_DEPTH_TIMES[dk] = now_mono

            ltp = message.get("ltp")
            if ltp is None or float(ltp) <= 0:
                return

            now_ts = time.time()
            self._last_tick_at = now_mono
            MarketDataService._last_fyers_tick_time = now_ts
            MarketDataService._fyers_token_valid = True
            MarketDataService._active_engine = "PRIMARY_FYERS"
            MarketDataService._fyers_cooldown_until = 0.0

            price = round(float(ltp), 2)
            calc_change = float(message.get("ch", 0.0) or 0.0)
            calc_change_pct = float(message.get("chp", 0.0) or 0.0)
            volume = int(message.get("vol_traded_today", message.get("volume", 0)) or 0)
            prev_close = float(message.get("prev_close_price", 0.0) or 0.0)
            open_price = float(message["open_price"]) if "open_price" in message and message["open_price"] is not None else None
            high_price = float(message["high_price"]) if "high_price" in message and message["high_price"] is not None else None
            low_price = float(message["low_price"]) if "low_price" in message and message["low_price"] is not None else None
            timestamp = str(message.get("timestamp") or datetime.now(timezone.utc).isoformat())

            if calc_change != 0.0 and (prev_close <= 0.0 or abs(prev_close - price) < 1e-4):
                prev_close = round(price - calc_change, 2)
            elif prev_close <= 0.0:
                prev_close = price

            if calc_change == 0.0 and calc_change_pct != 0.0 and prev_close > 0.0:
                calc_change = round(price - prev_close, 2)
            elif calc_change_pct == 0.0 and calc_change != 0.0 and prev_close > 0.0:
                calc_change_pct = round((calc_change / prev_close) * 100.0, 2)

            msg_type = str(message.get("type") or "").strip().lower()

            # Packet contract-type guard: reject index-packet <-> scrip-symbol cross-contamination
            if fyers_upper.endswith("-INDEX") and msg_type == "sf":
                logger.warning(f"Rejected mismatched scrip packet type='sf' for index {fyers_sym} (ltp=₹{price})")
                return
            if fyers_upper.endswith("-EQ") and msg_type == "if":
                logger.warning(f"Rejected mismatched index packet type='if' for equity {fyers_sym} (ltp=₹{price})")
                return

            # Intra-tick OHLC consistency check (prevents corrupted unscaled/other-scrip LTP values)
            if high_price is not None and low_price is not None and high_price > 0 and low_price > 0:
                if price > high_price * 1.02 or price < low_price * 0.98:
                    logger.warning(
                        f"Rejected inconsistent Fyers tick for {target_symbol}: ltp=₹{price} outside [L=₹{low_price}, H=₹{high_price}]"
                    )
                    return

            # Guard against corrupt/outlier single WebSocket spikes (>22% vs prev_close, >12% instant jump, or >28% vs reference)
            if prev_close > 0 and abs(price - prev_close) / prev_close > 0.22:
                logger.warning(f"Rejected anomalous Fyers tick for {target_symbol}: ltp=₹{price} vs prev_close=₹{prev_close}")
                return
            recent_q = get_fresh_memory_quote(target_symbol, max_age_seconds=15.0)
            if recent_q:
                recent_p = float(recent_q.get("price") or 0.0)
                if recent_p > 0 and abs(price - recent_p) / recent_p > 0.12:
                    logger.warning(f"Rejected sudden Fyers tick spike for {target_symbol}: ₹{price} vs recent ₹{recent_p}")
                    return
            ref_p = _REFERENCE_PRICES.get(target_symbol.upper())
            if ref_p and ref_p > 0 and abs(price - ref_p) / ref_p > 0.28:
                logger.warning(f"Rejected cross-symbol Fyers tick outlier for {target_symbol}: ₹{price} vs baseline ₹{ref_p}")
                return
            _REFERENCE_PRICES[target_symbol.upper()] = price

            # Update in-memory Redis cache asynchronously
            oi_val = int(message.get("oi", message.get("open_interest", 0)) or 0)
            bid_val = float(message.get("bid_price", 0.0) or 0.0) or None
            ask_val = float(message.get("ask_price", 0.0) or 0.0) or None
            if self._loop and self._loop.is_running():
                from backend.api.websocket import broadcast_market_update

                # 1. Dispatch WebSocket broadcast to all connected web clients
                asyncio.run_coroutine_threadsafe(
                    broadcast_market_update(
                        symbol=target_symbol,
                        price=price,
                        change=round(calc_change, 2),
                        change_pct=round(calc_change_pct, 2),
                        volume=volume,
                        timestamp=timestamp,
                        open_price=open_price,
                        high_price=high_price,
                        low_price=low_price,
                        source="Fyers WebSocket Stream",
                        data_status="realtime",
                        oi=oi_val if oi_val > 0 else None,
                        bid_price=bid_val,
                        ask_price=ask_val,
                        obi=packet_obi,
                    ),
                    self._loop
                )

                # 2. Update cache key under both target_symbol and original format so REST requests get instant cache hit
                cached_quote = {
                    "symbol": target_symbol,
                    "price": price,
                    "previous_close": round(prev_close, 2),
                    "change": round(calc_change, 2),
                    "change_pct": round(calc_change_pct, 2),
                    "volume": volume,
                    "oi": oi_val if oi_val > 0 else None,
                    "bid_price": bid_val,
                    "ask_price": ask_val,
                    "open": open_price,
                    "high": high_price,
                    "low": low_price,
                    "52w_high": high_price if high_price else 0.0,
                    "52w_low": low_price if low_price else 0.0,
                    "timestamp": timestamp,
                    "source": "Fyers API",
                    "data_status": "realtime"
                }

                # Update in-memory quote store immediately with monotonic freshness timestamps
                _MEMORY_QUOTES[target_symbol] = cached_quote
                _MEMORY_QUOTES[fyers_sym] = cached_quote
                _MEMORY_QUOTES[clean_symbol] = cached_quote
                _MEMORY_QUOTE_TIMES[target_symbol] = now_mono
                _MEMORY_QUOTE_TIMES[fyers_sym] = now_mono
                _MEMORY_QUOTE_TIMES[clean_symbol] = now_mono

                # Throttle Redis writes to max 1 operation per 3.0s per symbol to eliminate Redis connection pool exhaustion
                if now_mono - _LAST_REDIS_QUOTE_SYNC.get(target_symbol, 0.0) >= 3.0:
                    _LAST_REDIS_QUOTE_SYNC[target_symbol] = now_mono
                    live_ttl = max(3, min(int(getattr(settings, "CACHE_TTL_QUOTE", 3) or 3), 10))

                    async def _sync_redis_quote_batch(quote_snap, aliases, ttl_sec):
                        try:
                            for key_alias in aliases:
                                await cache_set(f"quote:{key_alias}", quote_snap, ttl=ttl_sec)
                        except Exception:
                            pass

                    if self._loop and self._loop.is_running():
                        asyncio.run_coroutine_threadsafe(
                            _sync_redis_quote_batch(cached_quote, (target_symbol, fyers_sym, clean_symbol), live_ttl),
                            self._loop
                        )

        except Exception as e:
            logger.debug(f"Error handling Fyers tick: {e}")

    async def _resolve_and_cache_hsm_tokens(self, symbols: List[str]) -> None:
        """
        Pre-warms HSM tokens from Redis (24h TTL) and populates _HSM_TOKEN_MEMORY_CACHE.
        Offloads any external HTTP calls to asyncio.to_thread with strict 3.0s timeout
        and proper headers, then caches resolved values in Redis ('fyers:hsm_token:{symbol}')
        with 86400s TTL.
        """
        if not symbols:
            return

        # 1. Check Redis for any symbols not yet in local memory cache
        missing_in_memory = [s for s in symbols if s not in _HSM_TOKEN_MEMORY_CACHE]
        if missing_in_memory:
            try:
                for s in missing_in_memory:
                    val = await cache_get(f"fyers:hsm_token:{s}")
                    if val and isinstance(val, dict) and "fyToken" in val:
                        _HSM_TOKEN_MEMORY_CACHE[s] = val
            except Exception as e:
                logger.debug(f"Redis HSM cache read notice: {e}")

        # 2. For symbols still missing, perform offloaded HTTP query with 3.0s timeout
        still_missing = [s for s in symbols if s not in _HSM_TOKEN_MEMORY_CACHE]
        if still_missing and self._access_token:
            auth_header = f"{self._client_id}:{self._access_token}" if self._client_id else self._access_token
            resolved = await asyncio.to_thread(self._fetch_hsm_tokens_http, still_missing, auth_header)
            if resolved:
                try:
                    for sym, data_val in resolved.items():
                        _HSM_TOKEN_MEMORY_CACHE[sym] = data_val
                        await cache_set(f"fyers:hsm_token:{sym}", data_val, ttl=86400)
                except Exception as e:
                    logger.debug(f"Redis HSM cache write notice: {e}")

    @staticmethod
    def _fetch_hsm_tokens_http(symbols: List[str], auth_header: str) -> Dict[str, dict]:
        """Synchronous HTTP call to Fyers quotes endpoint guarded by 3.0s timeout."""
        import urllib.parse
        import requests
        results = {}
        try:
            symbols_query = ",".join(symbols)
            data = {"symbols": symbols_query}
            url = f"https://api-t1.fyers.in/data/quotes?{urllib.parse.urlencode(data)}"
            headers = {
                "Authorization": auth_header,
                "Content-Type": "application/json",
                "version": "3",
            }
            resp = requests.get(url, headers=headers, timeout=3.0)
            payload = resp.json()
            if "d" in payload:
                for item in payload["d"]:
                    if item.get("s") == "ok" and "v" in item:
                        sym_name = item["v"].get("symbol")
                        if sym_name:
                            results[sym_name] = item["v"]
        except Exception as e:
            logger.warning(f"External HSM token HTTP fetch error: {e}")
        return results

    async def _subscribe_chunks(self, symbols: List[str]) -> None:
        """
        Chunks symbols into batches of 20 and executes self._socket.subscribe()
        inside fast_control_executor guarded by 3.0s timeout. Filters out invalid
        Fyers tickers (e.g. -300 rejected symbols) cleanly.
        """
        symbols = [s for s in symbols if s and s not in self._invalid_symbols]
        if not symbols or not self._socket or not self.is_connected:
            return

        # Pre-resolve and warm HSM tokens in Redis & memory
        await self._resolve_and_cache_hsm_tokens(symbols)

        from backend.core.executors import run_in_fast_executor

        # Batch into chunks of 20 as per interface contract
        chunk_size = 20
        total_chunks = (len(symbols) + chunk_size - 1) // chunk_size

        for idx, i in enumerate(range(0, len(symbols), chunk_size)):
            chunk = symbols[i : i + chunk_size]
            if idx > 0:
                # Pacing delay between chunks to respect broker burst limits
                await asyncio.sleep(0.1)

            try:
                if hasattr(self._socket, "subscribe"):
                    await asyncio.wait_for(
                        run_in_fast_executor(self._socket.subscribe, symbols=chunk, data_type="SymbolUpdate"),
                        timeout=6.0
                    )
            except asyncio.TimeoutError:
                logger.warning(f"Socket subscribe chunk timed out after 6.0s for chunk {idx + 1}/{total_chunks}")
            except Exception as e:
                logger.warning(f"Error subscribing chunk {chunk}: {e}")

        logger.info(f"Fyers WebSocket subscribed to {len(symbols)} symbols in {total_chunks} chunk(s).")

    @staticmethod
    def _to_cache_symbol(f_sym: str) -> str:
        """Preserve F&O contract cache keys while mapping equities/indices to Yahoo keys."""
        from backend.services.expiry_calendar import is_fno_contract_token
        upper = str(f_sym or "").upper()
        if is_fno_contract_token(upper):
            return upper
        from backend.services.market_data import MarketDataService
        return MarketDataService._normalise_yf_symbol(f_sym)

    @staticmethod
    def build_near_next_futures_symbols(ref_date=None) -> List[str]:
        """Build near-month and next-month NIFTY/BANKNIFTY Fyers futures tickers (<= 4 symbols, max 8)."""
        from datetime import date
        from backend.services.expiry_calendar import compute_expiry_schedule

        contracts: List[str] = []
        seen = set()
        for underlying in ("NIFTY", "BANKNIFTY"):
            sched = compute_expiry_schedule(underlying, ref_date=ref_date)
            for key in ("next_monthly_expiry", "following_monthly_expiry"):
                raw_dt = sched.get(key)
                if not raw_dt:
                    continue
                dt = date.fromisoformat(str(raw_dt)[:10]) if isinstance(raw_dt, str) else raw_dt
                ticker = f"NSE:{underlying}{dt.strftime('%y%b').upper()}FUT"
                if ticker not in seen:
                    seen.add(ticker)
                    contracts.append(ticker)
        return contracts[:8]

    async def subscribe_symbols(self, symbols: List[str]) -> None:
        """
        Dynamically subscribe to symbols using strict LRU eviction (`MAX_WS_SUBSCRIPTIONS=80`)
        with explicit socket `.unsubscribe()` cleanup (`U-231`).
        """
        if not symbols:
            return

        from backend.services.market_data import MarketDataService

        new_fyers_symbols: List[str] = []
        evicted_symbols: List[str] = []
        now_m = time.monotonic()

        async with self._lock:
            default_set = set(self._default_indices)
            # Ensure _sub_lru stays synced if external tests mutate _subscribed_symbols directly
            for existing in list(self._subscribed_symbols):
                if existing not in self._sub_lru:
                    self._sub_lru[existing] = now_m

            for s in symbols:
                if not s:
                    continue
                f_sym = MarketDataService._normalise_symbol(s)
                if f_sym in self._invalid_symbols or f_sym in MarketDataService._invalid_fyers_symbols:
                    continue
                yf_sym = self._to_cache_symbol(f_sym)
                self._symbol_map[f_sym] = yf_sym

                if f_sym in self._subscribed_symbols:
                    self._sub_lru[f_sym] = now_m
                    self._sub_lru.move_to_end(f_sym)
                    continue

                while len(self._subscribed_symbols) >= MAX_WS_SUBSCRIPTIONS:
                    victim = next(
                        (
                            k for k in self._sub_lru.keys()
                            if k not in default_set and k != self._active_depth_symbol
                        ),
                        None,
                    )
                    if victim is None:
                        break
                    self._sub_lru.pop(victim, None)
                    self._subscribed_symbols.discard(victim)
                    self._symbol_map.pop(victim, None)
                    evicted_symbols.append(victim)

                if len(self._subscribed_symbols) < MAX_WS_SUBSCRIPTIONS:
                    self._subscribed_symbols.add(f_sym)
                    self._sub_lru[f_sym] = now_m
                    self._sub_lru.move_to_end(f_sym)
                    new_fyers_symbols.append(f_sym)

        if self._socket and self.is_connected:
            if evicted_symbols and hasattr(self._socket, "unsubscribe"):
                try:
                    from backend.core.executors import run_in_fast_executor
                    await asyncio.wait_for(
                        run_in_fast_executor(self._socket.unsubscribe, symbols=evicted_symbols, data_type="SymbolUpdate"),
                        timeout=3.0,
                    )
                except Exception as exc:
                    logger.debug(f"Fyers WS LRU unsubscribe skipped: {exc}")
            if new_fyers_symbols:
                await self._subscribe_chunks(new_fyers_symbols)

    async def subscribe_active_depth(self, symbol: str) -> None:
        """
        Subscribe `DepthUpdate` strictly for `<= 1` active chart scrip at a time (`U-185`),
        auto-unsubscribing the prior chart scrip to satisfy Fyers' single-depth/TBT discipline.
        """
        if not symbol:
            return
        from backend.services.market_data import MarketDataService

        f_sym = MarketDataService._normalise_symbol(symbol)
        if not f_sym or f_sym.endswith("-INDEX") or f_sym in self._invalid_symbols:
            return

        await self.subscribe_symbols([symbol])
        prev_sym: Optional[str] = None
        async with self._lock:
            if self._active_depth_symbol == f_sym:
                return
            prev_sym = self._active_depth_symbol
            self._active_depth_symbol = f_sym

        if self._socket and self.is_connected:
            from backend.core.executors import run_in_fast_executor
            if prev_sym and hasattr(self._socket, "unsubscribe"):
                try:
                    await asyncio.wait_for(
                        run_in_fast_executor(self._socket.unsubscribe, symbols=[prev_sym], data_type="DepthUpdate"),
                        timeout=2.5,
                    )
                except Exception:
                    pass
            if hasattr(self._socket, "subscribe"):
                try:
                    await asyncio.wait_for(
                        run_in_fast_executor(self._socket.subscribe, symbols=[f_sym], data_type="DepthUpdate"),
                        timeout=3.0,
                    )
                except Exception as exc:
                    logger.debug(f"Fyers DepthUpdate subscribe skipped for {f_sym}: {exc}")

    async def stop(self) -> None:
        """
        Acquires lifecycle lock and cleanly closes the WebSocket connection.
        Offloads thread joins to worker thread guarded by 3.0s timeout to prevent loop freezing.
        """
        async with self._lifecycle_lock:
            await self._stop_internal()

    async def _stop_internal(self) -> None:
        self._is_running = False
        self._is_connected = False
        self._connected_at = 0.0
        sock = self._socket
        self._socket = None
        if sock:
            try:
                if hasattr(sock, "close_connection"):
                    await asyncio.wait_for(
                        asyncio.to_thread(sock.close_connection),
                        timeout=3.0
                    )
            except asyncio.TimeoutError:
                logger.warning("Fyers Data Socket close_connection timed out after 3.0s (thread join delayed). Cleanly abandoning socket reference.")
            except Exception as e:
                logger.debug(f"Error closing FyersDataSocket: {e}")
        logger.info("Fyers Data Socket closed.")

    async def restart(self) -> bool:
        """
        Acquires lifecycle lock, stops existing socket cleanly, and re-initiates connection.
        Serialized through _lifecycle_lock to prevent race conditions or duplicate socket allocations.
        """
        async with self._lifecycle_lock:
            logger.info("Restarting Fyers Data Socket stream with updated credentials (lifecycle locked)...")
            await self._stop_internal()
            return await self._start_internal()


# Global singleton instance
fyers_stream_service = FyersStreamService.get_instance()
