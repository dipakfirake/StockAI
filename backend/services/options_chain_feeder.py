"""
Live Fyers / NSE Option Chain Feeder (`U-141`, `U-142`, `U-143`).

Enforces strict single-flight coalescing & Redis TTL caching (`15-30s` market open,
`180s` closed) so browser refreshes never trigger burst REST polling:
  1. Fyers REST v3 Option Chain (`/data/options-chain-v3`, governed by `FyersRateGovernor` + daily ledger)
  2. NSE India Option Chain JSON API (`/api/option-chain-indices` / `option-chain-equities`)
  3. Deterministic Black-Scholes modeled fallback explicitly labeled `"is_simulated_chain": True`
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime
from typing import Any, Dict, List, Optional

import httpx

from backend.core.cache import cache_get, cache_set
from backend.core.cache_manager import cache_manager
from backend.core.logging_config import get_logger
from backend.services.expiry_calendar import compute_expiry_schedule, get_lot_size, normalize_fno_key
from backend.services.options_engine import BlackScholesEngine, OptionsChainGenerator

logger = get_logger(__name__)

_NSE_OPTION_INDEX_NAMES = {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY"}
_FYERS_OC_URL = "https://api-t1.fyers.in/data/options-chain-v3"


def _parse_any_expiry_str(raw: str, fallback_iso: str) -> str:
    s = str(raw or "").strip()
    if not s:
        return fallback_iso
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(s[:11], fmt).date().isoformat()
        except ValueError:
            continue
    return fallback_iso


def _assemble_normalized_chain(
    *,
    symbol: str,
    spot_price: float,
    effective_iv: float,
    raw_rows: Dict[float, Dict[str, dict]],
    expiry_iso: str,
    dte: int,
    chain_source: str,
    is_simulated: bool,
) -> Optional[Dict[str, Any]]:
    if spot_price <= 0 or not raw_rows:
        return None

    lot_size = get_lot_size(symbol, spot_price=spot_price)
    r = 0.07
    T = max(1.0 / 365.0, float(max(1, dte)) / 365.0)
    chain: List[Dict[str, Any]] = []
    tot_ce_oi = 0
    tot_pe_oi = 0
    tot_ce_chg = 0
    tot_pe_chg = 0

    for strike in sorted(raw_rows.keys()):
        pair = raw_rows[strike]
        ce_raw = pair.get("CE") or {}
        pe_raw = pair.get("PE") or {}
        ce_iv = float(ce_raw.get("iv") or 0.0)
        pe_iv = float(pe_raw.get("iv") or 0.0)
        sig_ce = max(0.08, (ce_iv / 100.0) if ce_iv > 1.0 else (effective_iv / 100.0))
        sig_pe = max(0.08, (pe_iv / 100.0) if pe_iv > 1.0 else (effective_iv / 100.0))

        bs_ce = BlackScholesEngine.calculate_greeks(spot_price, strike, T, r, sig_ce, is_call=True)
        bs_pe = BlackScholesEngine.calculate_greeks(spot_price, strike, T, r, sig_pe, is_call=False)

        ce_ltp = float(ce_raw.get("ltp") or 0.0) or bs_ce["premium"]
        pe_ltp = float(pe_raw.get("ltp") or 0.0) or bs_pe["premium"]
        ce_oi = int(ce_raw.get("oi") or 0)
        pe_oi = int(pe_raw.get("oi") or 0)
        ce_chg = int(ce_raw.get("oi_change") or 0)
        pe_chg = int(pe_raw.get("oi_change") or 0)

        tot_ce_oi += max(0, ce_oi)
        tot_pe_oi += max(0, pe_oi)
        tot_ce_chg += ce_chg
        tot_pe_chg += pe_chg

        chain.append({
            "strike": strike,
            "CE": {
                "lastPrice": round(ce_ltp, 2),
                "openInterest": ce_oi,
                "oiChange": ce_chg,
                "impliedVolatility": round(sig_ce * 100.0, 2),
                "delta": bs_ce["delta"],
                "gamma": bs_ce["gamma"],
                "theta": bs_ce["theta"],
                "vega": bs_ce["vega"],
            },
            "PE": {
                "lastPrice": round(pe_ltp, 2),
                "openInterest": pe_oi,
                "oiChange": pe_chg,
                "impliedVolatility": round(sig_pe * 100.0, 2),
                "delta": bs_pe["delta"],
                "gamma": bs_pe["gamma"],
                "theta": bs_pe["theta"],
                "vega": bs_pe["vega"],
            },
        })

    if len(chain) < 3:
        return None

    pcr = round(tot_pe_oi / max(1, tot_ce_oi), 2) if (tot_ce_oi > 0 or tot_pe_oi > 0) else 1.0
    min_pain = float("inf")
    max_pain = chain[len(chain) // 2]["strike"]
    for row in chain:
        k = row["strike"]
        pain = 0.0
        for row_i in chain:
            st_i = row_i["strike"]
            if k > st_i:
                pain += (k - st_i) * row_i["CE"]["openInterest"]
            elif k < st_i:
                pain += (st_i - k) * row_i["PE"]["openInterest"]
        if pain < min_pain:
            min_pain = pain
            max_pain = k

    return {
        "symbol": symbol,
        "spot_price": round(spot_price, 2),
        "expiry_date": expiry_iso,
        "days_to_expiry": max(1, int(dte)),
        "pcr": pcr,
        "max_pain": max_pain,
        "lot_size": lot_size,
        "oi_change_total_ce": tot_ce_chg,
        "oi_change_total_pe": tot_pe_chg,
        "is_simulated_chain": is_simulated,
        "chain_source": chain_source,
        "chain": chain,
    }


async def _fetch_fyers_option_chain(symbol: str, spot_price: float, effective_iv: float) -> Optional[Dict[str, Any]]:
    from backend.services.market_data import MarketDataService, market_data_service
    from backend.services.fyers_rate_governor import PRIORITY_INTERACTIVE, fyers_rate_governor

    if not MarketDataService._fyers_token_valid:
        return None
    allowed = await MarketDataService.check_and_record_fyers_rate_budget(priority=1)
    if not allowed:
        return None

    fyers = await market_data_service._get_fyers_client()
    cid = getattr(fyers, "client_id", None) or MarketDataService._last_loaded_client_id
    tok = getattr(fyers, "token", None) or MarketDataService._last_loaded_token
    if not cid or not tok:
        return None

    fyers_sym = MarketDataService._normalise_symbol(symbol)
    headers = {"Authorization": f"{cid}:{tok}"}
    params = {"symbol": fyers_sym, "strikecount": 15}

    async def _do_http():
        async with httpx.AsyncClient(timeout=4.0) as client:
            resp = await client.get(_FYERS_OC_URL, params=params, headers=headers)
            if resp.status_code == 200:
                return resp.json()
            return {"code": resp.status_code, "message": resp.text[:200]}

    data = await fyers_rate_governor.execute(
        _do_http,
        priority=PRIORITY_INTERACTIVE,
        coalescing_key=f"oc:{fyers_sym}",
        timeout=5.0,
    )
    if not isinstance(data, dict) or str(data.get("s", "")).lower() != "ok":
        code = data.get("code") if isinstance(data, dict) else None
        msg = str((data or {}).get("message") or "").lower() if isinstance(data, dict) else ""
        if code in (-15, -16, -17, 401) or any(tok_err in msg for tok_err in ("invalid token", "token expired", "unauthorized")):
            MarketDataService.mark_fyers_token_expired(f"optionchain code={code}")
        return None

    oc_payload = data.get("data") or {}
    raw_list = oc_payload.get("optionsChain") or []
    if not isinstance(raw_list, list) or not raw_list:
        return None

    sched = compute_expiry_schedule(symbol)
    expiry_list = oc_payload.get("expiryData") or []
    exp_iso = sched["active_expiry"]
    if isinstance(expiry_list, list) and expiry_list and isinstance(expiry_list[0], dict):
        exp_iso = _parse_any_expiry_str(expiry_list[0].get("date") or expiry_list[0].get("expiry"), exp_iso)

    try:
        dte = max(1, (date.fromisoformat(exp_iso) - date.today()).days)
    except Exception:
        dte = int(sched["dte_active"])

    by_strike: Dict[float, Dict[str, dict]] = {}
    spot_from_oc = spot_price
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        opt_type = str(item.get("option_type") or "").strip().upper()
        strike = float(item.get("strike_price") or -1)
        if opt_type not in ("CE", "PE"):
            if float(item.get("ltp") or 0.0) > 0:
                spot_from_oc = float(item["ltp"])
            continue
        if strike <= 0:
            continue
        by_strike.setdefault(strike, {})[opt_type] = {
            "ltp": float(item.get("ltp") or 0.0),
            "oi": int(item.get("oi") or 0),
            "oi_change": int(item.get("oich") or item.get("oi_change") or 0),
            "iv": float(item.get("iv") or 0.0),
        }

    return _assemble_normalized_chain(
        symbol=symbol,
        spot_price=spot_from_oc,
        effective_iv=effective_iv,
        raw_rows=by_strike,
        expiry_iso=exp_iso,
        dte=dte,
        chain_source="Fyers Live Option Chain",
        is_simulated=False,
    )


async def _fetch_nse_option_chain(symbol: str, spot_price: float, effective_iv: float) -> Optional[Dict[str, Any]]:
    import os
    if os.getenv("PYTEST_CURRENT_TEST"):
        return None
    from backend.data.ingestion.nse_scraper import nse_scraper

    norm_key = normalize_fno_key(symbol)
    if norm_key == "SENSEX":
        return None
    try:
        session = await nse_scraper.get_session()
        if norm_key in _NSE_OPTION_INDEX_NAMES:
            url = f"https://www.nseindia.com/api/option-chain-indices?symbol={norm_key}"
        else:
            url = f"https://www.nseindia.com/api/option-chain-equities?symbol={norm_key}"
        async with session.get(url, timeout=3.0) as resp:
            if resp.status != 200:
                return None
            payload = await resp.json()
    except Exception:
        return None

    records = (payload or {}).get("records") or {}
    rows = records.get("data") or []
    expiries = records.get("expiryDates") or []
    if not rows:
        return None

    nearest_exp = str(expiries[0]) if expiries else None
    sched = compute_expiry_schedule(symbol)
    exp_iso = _parse_any_expiry_str(nearest_exp or "", sched["active_expiry"])
    try:
        dte = max(1, (date.fromisoformat(exp_iso) - date.today()).days)
    except Exception:
        dte = int(sched["dte_active"])

    spot_nse = float(records.get("underlyingValue") or spot_price or 0.0)
    by_strike: Dict[float, Dict[str, dict]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        if nearest_exp and row.get("expiryDate") != nearest_exp:
            continue
        st = float(row.get("strikePrice") or 0.0)
        if st <= 0 or (spot_nse > 0 and abs(st - spot_nse) / spot_nse > 0.18):
            continue
        pair: Dict[str, dict] = {}
        for side in ("CE", "PE"):
            s_obj = row.get(side)
            if isinstance(s_obj, dict):
                pair[side] = {
                    "ltp": float(s_obj.get("lastPrice") or 0.0),
                    "oi": int(s_obj.get("openInterest") or 0),
                    "oi_change": int(s_obj.get("changeinOpenInterest") or 0),
                    "iv": float(s_obj.get("impliedVolatility") or 0.0),
                }
        if pair:
            by_strike[st] = pair

    # Keep closest ~31 strikes around spot
    if len(by_strike) > 31 and spot_nse > 0:
        nearest_strikes = sorted(by_strike.keys(), key=lambda x: abs(x - spot_nse))[:31]
        by_strike = {k: by_strike[k] for k in nearest_strikes}

    return _assemble_normalized_chain(
        symbol=symbol,
        spot_price=spot_nse,
        effective_iv=effective_iv,
        raw_rows=by_strike,
        expiry_iso=exp_iso,
        dte=dte,
        chain_source="NSE Live Option Chain",
        is_simulated=False,
    )


async def fetch_option_chain(
    symbol: str,
    spot_price: float,
    effective_iv: float = 15.0,
) -> Dict[str, Any]:
    """
    Fetch option chain via single-flight coalescing (`U-141`):
    Fyers `/data/options-chain-v3` -> NSE Option Chain API -> Honest Black-Scholes Modeled Fallback.
    """
    from backend.data.ingestion.nse_scraper import nse_scraper

    norm = normalize_fno_key(symbol)
    ck = f"market:options_chain:feeder:v1:{norm}"
    cached = await cache_get(ck)
    if isinstance(cached, dict) and cached.get("chain") and not cached.get("is_simulated_chain", True):
        return cached

    async def _load() -> Dict[str, Any]:
        cached_in = await cache_get(ck)
        if isinstance(cached_in, dict) and cached_in.get("chain") and not cached_in.get("is_simulated_chain", True):
            return cached_in

        try:
            fyers_res = await _fetch_fyers_option_chain(symbol, spot_price, effective_iv)
            if fyers_res and fyers_res.get("chain"):
                ttl = 20 if nse_scraper.is_market_open() else 180
                await cache_set(ck, fyers_res, ttl=ttl)
                return fyers_res
        except Exception as exc:
            logger.debug(f"[OptionsFeeder] Fyers OC skipped for {symbol}: {exc}")

        try:
            nse_res = await _fetch_nse_option_chain(symbol, spot_price, effective_iv)
            if nse_res and nse_res.get("chain"):
                ttl = 25 if nse_scraper.is_market_open() else 180
                await cache_set(ck, nse_res, ttl=ttl)
                return nse_res
        except Exception as exc:
            logger.debug(f"[OptionsFeeder] NSE OC skipped for {symbol}: {exc}")

        return OptionsChainGenerator.generate_chain(symbol, spot_price, effective_iv)

    return await cache_manager.single_flight.execute(f"sf:{ck}", _load)
