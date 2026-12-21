"""
Official NSE & BSE EOD Bhavcopy Ingestion + Vectorized Full-Market Funnel Service.

Design goals:
1. Zero rate-limit bans: Downloads 1 market-wide NSE UDiFF zip, 1 NSE delivery CSV,
   and 1 BSE UDiFF CSV per trading day (2-3 static CDN requests total vs 6,000+ per-stock hits).
2. Zero external strategy leakage: Standard browser headers, full-market anonymous downloads.
3. Exact exchange parity + split continuity: Deduplicates by ISIN (NSE preferred, BSE-exclusive
   retained as `.BO`), excludes BSE debt/govt/Z-group noise, and automatically rescales
   historical candles on corporate splits/bonuses via `PrvsClsgPric`.
4. Postgres/Neon egress optimization: Narrow-column SQL queries + chunked upserts +
   vectorized NumPy Stage 1-2 filtering reducing ~5,900 equities -> Top 45 candidates in <3s.
"""

from __future__ import annotations

import asyncio
import csv
import io
import math
import os
import re
import zipfile
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Optional, Tuple

import httpx
import numpy as np
from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from backend.core.database import AsyncSessionLocal
from backend.core.executors import run_in_ml_executor
from backend.core.logging_config import get_logger
from backend.data.ingestion.nse_scraper import nse_scraper
from backend.models.candle import Candle
from backend.models.market_foundations import (
    FnoLotMaster,
    FuturesDailyBar,
    OptionIvHistory,
    StockDeliveryDaily,
)
from backend.models.stock import Stock

logger = get_logger(__name__)

# Neutral desktop browser headers (no platform branding or custom tracking strings)
_ARCHIVE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.9",
}

_NSE_EQUITY_SERIES = {"EQ", "BE", "BZ", "SM", "ST"}
_BSE_EQUITY_SERIES = {"A", "B", "X", "T", "XT"}
_VALID_SYMBOL_RE = re.compile(r"^[A-Z0-9\-\&]{1,24}\.(NS|BO)$")


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    s = str(val).strip().replace(",", "")
    if not s or s in ("-", "NA", "N/A", "null", "None"):
        return default
    try:
        num = float(s)
        return num if math.isfinite(num) else default
    except (ValueError, TypeError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    num = _safe_float(val, float(default))
    try:
        return max(0, int(round(num)))
    except Exception:
        return default


@dataclass
class BhavcopyEquityRecord:
    symbol: str
    name: str
    exchange: str
    isin: Optional[str]
    series: str
    bse_scrip_code: Optional[str]
    trade_date: date
    open: float
    high: float
    low: float
    close: float
    prev_close: float
    volume: int
    turnover_rs: float
    delivery_pct: Optional[float]
    delivery_qty: Optional[int] = None


def parse_nse_delivery_metrics_csv(csv_text: str) -> Dict[str, Dict[str, Any]]:
    """
    Parse NSE `sec_bhavdata_full_*.csv` returning symbol ->
    `{"delivery_pct": float, "delivery_qty": int, "traded_qty": int}` (`U-054`).
    """
    deliv_map: Dict[str, Dict[str, Any]] = {}
    if not csv_text:
        return deliv_map
    reader = csv.DictReader(io.StringIO(csv_text))
    for raw_row in reader:
        row = {str(k).strip(): str(v).strip() for k, v in raw_row.items() if k is not None}
        series = row.get("SERIES", "")
        if series not in _NSE_EQUITY_SERIES:
            continue
        sym = row.get("SYMBOL", "").upper()
        if not sym:
            continue
        deliv_pct = _safe_float(row.get("DELIV_PER"), -1.0)
        deliv_qty = _safe_int(row.get("DELIV_QTY"), 0)
        traded_qty = _safe_int(row.get("TTL_TRD_QNTY"), 0)
        if deliv_pct >= 0.0 or deliv_qty > 0:
            if series == "EQ" or sym not in deliv_map:
                deliv_map[sym] = {
                    "delivery_pct": round(deliv_pct, 2) if deliv_pct >= 0.0 else None,
                    "delivery_qty": deliv_qty if deliv_qty > 0 else None,
                    "traded_qty": traded_qty,
                }
    return deliv_map


def parse_nse_delivery_csv(csv_text: str) -> Dict[str, float]:
    """Parse NSE `sec_bhavdata_full_*.csv` returning symbol -> DELIV_PER percentage."""
    metrics = parse_nse_delivery_metrics_csv(csv_text)
    return {
        sym: float(m["delivery_pct"])
        for sym, m in metrics.items()
        if m.get("delivery_pct") is not None
    }


def _parse_fo_date(val: Any) -> Optional[date]:
    s = str(val or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%B-%Y", "%d/%m/%Y", "%Y%m%d"):
        try:
            return datetime.strptime(s[:11].rstrip(", "), fmt).date()
        except ValueError:
            continue
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


def _canonical_fo_underlying(tckr: str, inst: str) -> str:
    t = (tckr or "").strip().upper()
    alias = {
        "NIFTY": "^NSEI",
        "NIFTY50": "^NSEI",
        "BANKNIFTY": "^NSEBANK",
        "FINNIFTY": "^CNXFIN",
        "MIDCPNIFTY": "^NSEMDCP50",
        "NIFTYIT": "^CNXIT",
        "SENSEX": "^BSESN",
    }
    if t in alias:
        return alias[t]
    if inst in ("FUTIDX", "IDF", "OPTIDX", "IDO"):
        return f"^{t}" if not t.startswith("^") else t
    return f"{t}.NS" if not (t.endswith(".NS") or t.endswith(".BO")) else t


def parse_nse_fo_bhavcopy_full_csv(
    csv_text: str,
    trade_date: date,
) -> Dict[str, Any]:
    """
    Parse NSE UDiFF (`FinInstrmTp`, `TckrSymb`, `XpryDt`, `ClsPric`, `SttlmPric`,
    `OpnIntrst`, `ChngInOpnIntrst`, `TtlTradgVol`, `TtlTrfVal`, `NewBrdLotQty`) OR
    legacy NSE FO Bhavcopy CSV (`U-173`, `U-143`, `U-044`).

    Returns:
      - `futures_bars`: List[dict] for `futures_daily_bars` (sorted Near=1, Next=2, Far=3 per underlying)
      - `options_summary`: List[dict] for `option_iv_history` (daily PCR, Call Wall, Put Wall, Max Pain)
      - `lot_sizes`: Dict[str, int] extracted directly from exchange `NewBrdLotQty`/`MKT_LOT`
    """
    if not csv_text:
        return {"futures_bars": [], "options_summary": [], "lot_sizes": {}}

    reader = csv.DictReader(io.StringIO(csv_text))
    fut_grouped: Dict[str, List[dict]] = {}
    opt_agg: Dict[str, Dict[str, Any]] = {}
    lot_sizes: Dict[str, int] = {}

    for raw_row in reader:
        row = {str(k).strip(): str(v).strip() for k, v in raw_row.items() if k is not None}
        inst = str(row.get("FinInstrmTp") or row.get("INSTRUMENT") or "").strip().upper()
        tckr = str(row.get("TckrSymb") or row.get("SYMBOL") or "").strip().upper()
        if not inst or not tckr:
            continue

        underlying = _canonical_fo_underlying(tckr, inst)
        exp_dt = _parse_fo_date(row.get("XpryDt") or row.get("EXPIRY_DT"))
        if exp_dt is None:
            continue

        lot = _safe_int(row.get("NewBrdLotQty") or row.get("MKT_LOT") or row.get("LOT_SIZE"), 0)
        if lot > 0:
            lot_sizes[underlying] = lot
            lot_sizes[tckr] = lot

        is_future = inst in ("FUTIDX", "FUTSTK", "IDF", "STF")
        is_option = inst in ("OPTIDX", "OPTSTK", "IDO", "STO")

        oi = _safe_int(row.get("OpnIntrst") or row.get("OPEN_INT"), 0)
        chg_oi = int(round(_safe_float(row.get("ChngInOpnIntrst") or row.get("CHG_IN_OI"), 0.0)))
        contracts = _safe_int(row.get("TtlTradgVol") or row.get("CONTRACTS"), 0)
        close_p = _safe_float(row.get("ClsPric") or row.get("CLOSE"), 0.0)
        settle_p = _safe_float(row.get("SttlmPric") or row.get("SETTLE_PR"), close_p) or close_p

        if "TtlTrfVal" in row:
            turnover_rs = _safe_float(row.get("TtlTrfVal"), 0.0)
        else:
            turnover_rs = _safe_float(row.get("VAL_INLAKH"), 0.0) * 100_000.0

        if is_future:
            px = close_p if close_p > 0 else settle_p
            if px <= 0:
                continue
            fut_grouped.setdefault(underlying, []).append({
                "underlying": underlying,
                "expiry_date": exp_dt,
                "trade_date": trade_date,
                "instrument": "FUTIDX" if inst in ("FUTIDX", "IDF") else "FUTSTK",
                "close": round(px, 4),
                "settle_price": round(settle_p, 4),
                "oi": oi,
                "chg_oi": chg_oi,
                "contracts": contracts,
                "turnover_rs": round(turnover_rs, 2),
                "lot_size": lot if lot > 0 else None,
            })
        elif is_option:
            opt_typ = str(row.get("OptnTp") or row.get("OPTION_TYP") or "").strip().upper()
            strike = _safe_float(row.get("StrkPric") or row.get("STRIKE_PR"), 0.0)
            if opt_typ not in ("CE", "PE") or strike <= 0:
                continue
            bucket = opt_agg.setdefault(underlying, {
                "ce_oi": 0, "pe_oi": 0, "ce_vol": 0, "pe_vol": 0,
                "strikes": {}, "near_exp": None, "near_prices": {},
            })
            if opt_typ == "CE":
                bucket["ce_oi"] += oi
                bucket["ce_vol"] += contracts
            else:
                bucket["pe_oi"] += oi
                bucket["pe_vol"] += contracts
            st_row = bucket["strikes"].setdefault(strike, {"ce_oi": 0, "pe_oi": 0})
            if opt_typ == "CE":
                st_row["ce_oi"] += oi
            else:
                st_row["pe_oi"] += oi
            if close_p > 0 or settle_p > 0:
                px_opt = close_p if close_p > 0 else settle_p
                cur_near = bucket["near_exp"]
                if cur_near is None or exp_dt < cur_near:
                    bucket["near_exp"] = exp_dt
                    bucket["near_prices"] = {strike: {opt_typ: px_opt}}
                elif exp_dt == cur_near:
                    bucket["near_prices"].setdefault(strike, {})[opt_typ] = px_opt

    futures_bars: List[dict] = []
    for underlying, rows in fut_grouped.items():
        # Deduplicate same expiry_date if repeated, keep ascending expiry -> Near=1, Next=2, Far=3
        by_exp: Dict[date, dict] = {}
        for r in sorted(rows, key=lambda x: x["expiry_date"]):
            by_exp[r["expiry_date"]] = r
        for rank_idx, exp_dt in enumerate(sorted(by_exp.keys())[:3], start=1):
            item = dict(by_exp[exp_dt])
            item["expiry_rank"] = rank_idx
            futures_bars.append(item)

    options_summary: List[dict] = []
    for underlying, agg in opt_agg.items():
        ce_oi = int(agg["ce_oi"])
        pe_oi = int(agg["pe_oi"])
        ce_vol = int(agg["ce_vol"])
        pe_vol = int(agg["pe_vol"])
        if ce_oi <= 0 and pe_oi <= 0:
            continue
        pcr_oi = round(pe_oi / max(1, ce_oi), 3)
        pcr_vol = round(pe_vol / max(1, ce_vol), 3) if (ce_vol > 0 or pe_vol > 0) else pcr_oi
        strikes_map = agg["strikes"]
        call_wall = max(strikes_map.keys(), key=lambda s: strikes_map[s]["ce_oi"]) if strikes_map else None
        put_wall = max(strikes_map.keys(), key=lambda s: strikes_map[s]["pe_oi"]) if strikes_map else None
        # Exact option-buyer loss / seller max pain strike across active strikes
        max_pain = None
        if strikes_map:
            sorted_st = sorted(strikes_map.keys())[:120]
            best_pain = None
            for test_k in sorted_st:
                pain = 0.0
                for k, v in strikes_map.items():
                    if test_k > k:
                        pain += (test_k - k) * v["ce_oi"]
                    elif test_k < k:
                        pain += (k - test_k) * v["pe_oi"]
                if best_pain is None or pain < best_pain:
                    best_pain = pain
                    max_pain = float(test_k)
        # Estimate daily ATM IV (%) from near-expiry ATM Straddle using Brenner-Subrahmanyam identity (`U-148`)
        atm_iv_pct = None
        near_bars = sorted(fut_grouped.get(underlying) or [], key=lambda x: x["expiry_date"])
        ref_spot = float(near_bars[0]["close"]) if near_bars else None
        near_exp_dt = bucket.get("near_exp")
        near_px_map = bucket.get("near_prices") or {}
        if ref_spot and ref_spot > 0 and near_px_map and near_exp_dt is not None:
            atm_k = min(near_px_map.keys(), key=lambda s: abs(s - ref_spot))
            atm_pair = near_px_map.get(atm_k) or {}
            ce_p = float(atm_pair.get("CE") or 0.0)
            pe_p = float(atm_pair.get("PE") or 0.0)
            if ce_p > 0 and pe_p > 0:
                dte_opt = max(1, (near_exp_dt - trade_date).days)
                T_opt = dte_opt / 365.0
                straddle = ce_p + pe_p
                sigma_est = (straddle / max(ref_spot, 1.0)) * math.sqrt(math.pi / (2.0 * T_opt)) * 100.0
                if 5.0 <= sigma_est <= 120.0:
                    atm_iv_pct = round(sigma_est, 2)

        options_summary.append({
            "symbol": underlying,
            "trade_date": trade_date,
            "atm_iv": atm_iv_pct,
            "pcr_oi": pcr_oi,
            "pcr_vol": pcr_vol,
            "call_wall": float(call_wall) if call_wall is not None else None,
            "put_wall": float(put_wall) if put_wall is not None else None,
            "max_pain": float(max_pain) if max_pain is not None else None,
        })

    if lot_sizes:
        try:
            from backend.services.expiry_calendar import update_dynamic_lot_sizes
            update_dynamic_lot_sizes(lot_sizes)
        except Exception:
            pass

    return {
        "futures_bars": futures_bars,
        "options_summary": options_summary,
        "lot_sizes": lot_sizes,
    }


def parse_nse_fno_ban_payload(raw_text: str) -> Dict[str, Dict[str, Any]]:
    """
    Parse NSE `fo_secban.csv` text OR NSE MWPL / combine-OI CSV/JSON into canonical symbol map (`U-156`):
    returns `{ "SAIL.NS": {"in_ban": True, "mwpl_used_pct": 97.5, "mwpl": 125000000}, ... }`.
    """
    out: Dict[str, Dict[str, Any]] = {}
    if not raw_text:
        return out
    stripped = raw_text.strip()
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            import json as _json
            obj = _json.loads(stripped)
            rows = obj if isinstance(obj, list) else (obj.get("data") or [])
            for r in rows:
                if not isinstance(r, dict):
                    continue
                tckr = str(r.get("symbol") or r.get("SYMBOL") or "").strip().upper()
                if not tckr:
                    continue
                sym = _canonical_fo_underlying(tckr, "FUTSTK")
                mwpl_v = _safe_int(r.get("mwpl") or r.get("MWPL"), 0)
                oi_v = _safe_int(r.get("oi") or r.get("openInterest") or r.get("NSE Open Interest"), 0)
                pct = _safe_float(r.get("mwpl_used_pct") or r.get("limit_used_pct") or r.get("Limit"), 0.0)
                if pct <= 0 and mwpl_v > 0 and oi_v > 0:
                    pct = round((oi_v / mwpl_v) * 100.0, 2)
                in_ban = bool(r.get("in_ban")) or pct >= 95.0
                out[sym] = {"in_ban": in_ban, "mwpl_used_pct": round(pct, 2), "mwpl": mwpl_v}
            return out
        except Exception:
            pass

    lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
    if not lines:
        return out

    # Detect MWPL CSV header vs simple secban list
    if any(tok in lines[0].upper() for tok in ("MWPL", "OPEN_INT", "NSE OPEN INTEREST")):
        reader = csv.DictReader(io.StringIO(stripped))
        for raw_row in reader:
            row = {str(k).strip().upper(): str(v).strip() for k, v in raw_row.items() if k is not None}
            tckr = str(row.get("SYMBOL") or row.get("TCKRSYMB") or row.get("NSE SYMBOL") or "").upper()
            if not tckr:
                continue
            sym = _canonical_fo_underlying(tckr, "FUTSTK")
            mwpl_v = _safe_int(row.get("MWPL"), 0)
            oi_v = _safe_int(row.get("NSE OPEN INTEREST") or row.get("OPEN INTEREST") or row.get("OI"), 0)
            pct = _safe_float(row.get("MWPL %") or row.get("LIMIT FOR NEXT DAY") or row.get("USED_PCT"), 0.0)
            if pct <= 0 and mwpl_v > 0 and oi_v > 0:
                pct = (oi_v / mwpl_v) * 100.0
            in_ban = pct >= 95.0 or ("BAN" in str(row.get("STATUS") or "").upper())
            out[sym] = {"in_ban": in_ban, "mwpl_used_pct": round(pct, 2), "mwpl": mwpl_v}
        return out

    for ln in lines:
        low = ln.lower()
        if "securities in ban" in low or "trade date" in low:
            continue
        # Formats seen in fo_secban.csv: "1,SAIL" or "SAIL" or "Date,SAIL"
        parts = [p.strip().upper() for p in ln.split(",") if p.strip()]
        if not parts:
            continue
        cand = parts[-1] if len(parts) >= 2 and parts[0].isdigit() else parts[0]
        if cand in ("SYMBOL", "SCRIP", "SR NO", "SR.NO") or not re.match(r"^[A-Z0-9\-\&]{2,20}$", cand):
            continue
        sym = _canonical_fo_underlying(cand, "FUTSTK")
        out[sym] = {"in_ban": True, "mwpl_used_pct": 95.5, "mwpl": 0}
    return out


def parse_nse_bulk_deals_csv(csv_text: str) -> Dict[str, Dict[str, float]]:
    """Parse NSE daily Bulk/Block Deal CSV returning `{SYM.NS: {"bulk_net_qty", "bulk_net_rs"}}` (`U-069`)."""
    out: Dict[str, Dict[str, float]] = {}
    if not csv_text:
        return out
    reader = csv.DictReader(io.StringIO(csv_text))
    for raw_row in reader:
        row = {str(k).strip().lower(): str(v).strip() for k, v in raw_row.items() if k is not None}
        sym = str(row.get("symbol") or row.get("tckrsymb") or "").strip().upper()
        if not sym or not sym.isalnum():
            continue
        side_raw = str(row.get("buy / sell") or row.get("buy/sell") or row.get("trade type") or "").strip().upper()
        qty = _safe_int(row.get("quantity traded") or row.get("quantity") or row.get("qty"), 0)
        px = _safe_float(row.get("trade price / wght. avg. price") or row.get("price") or row.get("trade price"), 0.0)
        if qty <= 0:
            continue
        sign = 1 if side_raw.startswith("B") else (-1 if side_raw.startswith("S") else 0)
        if sign == 0:
            continue
        key = f"{sym}.NS" if not (sym.endswith(".NS") or sym.endswith(".BO")) else sym
        bucket = out.setdefault(key, {"bulk_net_qty": 0, "bulk_net_rs": 0.0})
        bucket["bulk_net_qty"] += sign * qty
        bucket["bulk_net_rs"] = round(bucket["bulk_net_rs"] + (sign * qty * max(0.0, px)), 2)
    return out


def parse_nse_asm_gsm_csv(csv_text: str) -> Dict[str, str]:
    """Parse NSE ASM/GSM surveillance CSV returning `{SYM.NS: stage_label}` (`U-046`)."""
    out: Dict[str, str] = {}
    if not csv_text:
        return out
    reader = csv.DictReader(io.StringIO(csv_text))
    for raw_row in reader:
        row = {str(k).strip().lower(): str(v).strip() for k, v in raw_row.items() if k is not None}
        sym = str(row.get("symbol") or row.get("security") or row.get("tckrsymb") or "").strip().upper()
        if not sym:
            continue
        stage_raw = str(row.get("stage") or row.get("remarks") or row.get("asm stage") or row.get("gsm stage") or "").strip().upper()
        norm_stage = "STAGE_I"
        if "GSM" in stage_raw:
            if "IV" in stage_raw or "4" in stage_raw:
                norm_stage = "GSM_STAGE_IV"
            elif "III" in stage_raw or "3" in stage_raw:
                norm_stage = "GSM_STAGE_III"
            elif "II" in stage_raw or "2" in stage_raw:
                norm_stage = "GSM_STAGE_II"
            else:
                norm_stage = "GSM_STAGE_I"
        elif "II" in stage_raw or "STAGE 2" in stage_raw or stage_raw == "2":
            norm_stage = "STAGE_II"
        key = f"{sym}.NS" if not (sym.endswith(".NS") or sym.endswith(".BO")) else sym
        out[key] = norm_stage
    return out


def parse_nse_udiff_csv(
    csv_text: str,
    trade_date: date,
    deliv_map: Optional[Dict[str, Any]] = None,
) -> Dict[str, BhavcopyEquityRecord]:
    """
    Parse NSE UDiFF CM Bhavcopy CSV into canonical ISIN-keyed equity records.
    Returns dict keyed by ISIN (or `SYM.NS` if ISIN missing) preferring `EQ` series.
    """
    out: Dict[str, BhavcopyEquityRecord] = {}
    if not csv_text:
        return out
    deliv_map = deliv_map or {}
    reader = csv.DictReader(io.StringIO(csv_text))
    for raw_row in reader:
        series = str(raw_row.get("SctySrs") or "").strip().upper()
        if series not in _NSE_EQUITY_SERIES:
            continue
        tckr = str(raw_row.get("TckrSymb") or "").strip().upper()
        if not tckr:
            continue
        symbol = f"{tckr}.NS"
        if not _VALID_SYMBOL_RE.match(symbol):
            continue

        close_p = _safe_float(raw_row.get("ClsPric"))
        if close_p <= 0:
            continue
        open_p = _safe_float(raw_row.get("OpnPric"), close_p) or close_p
        high_p = max(_safe_float(raw_row.get("HghPric"), close_p), open_p, close_p)
        low_p = _safe_float(raw_row.get("LwPric"), close_p) or close_p
        low_p = min(low_p, open_p, close_p)
        prev_c = _safe_float(raw_row.get("PrvsClsgPric"), 0.0)
        vol = _safe_int(raw_row.get("TtlTradgVol"))
        val = _safe_float(raw_row.get("TtlTrfVal"))
        if val <= 0 and vol > 0:
            val = vol * close_p
        isin = str(raw_row.get("ISIN") or "").strip().upper() or None
        name = str(raw_row.get("FinInstrmNm") or tckr).strip()[:250] or tckr

        key = isin or symbol
        existing = out.get(key)
        if existing is not None and existing.series == "EQ" and series != "EQ":
            continue

        deliv_entry = deliv_map.get(tckr)
        if isinstance(deliv_entry, dict):
            deliv_pct_val = deliv_entry.get("delivery_pct")
            deliv_qty_val = deliv_entry.get("delivery_qty")
        else:
            deliv_pct_val = deliv_entry
            deliv_qty_val = None

        out[key] = BhavcopyEquityRecord(
            symbol=symbol,
            name=name,
            exchange="NSE",
            isin=isin,
            series=series,
            bse_scrip_code=None,
            trade_date=trade_date,
            open=round(open_p, 4),
            high=round(high_p, 4),
            low=round(low_p, 4),
            close=round(close_p, 4),
            prev_close=round(prev_c, 4),
            volume=vol,
            turnover_rs=val,
            delivery_pct=deliv_pct_val,
            delivery_qty=deliv_qty_val,
        )
    return out


def parse_bse_udiff_csv(
    csv_text: str,
    trade_date: date,
    existing_nse_isins: Optional[Dict[str, BhavcopyEquityRecord]] = None,
) -> Tuple[List[BhavcopyEquityRecord], Dict[str, str]]:
    """
    Parse BSE UDiFF CM Bhavcopy CSV cleanly:
    - Filters strictly `FinInstrmTp == 'STK'` and normal equity groups (`A/B/X/T/XT`),
      excluding debt (`F`), govt securities (`G`), ETFs (`E`), and `Z` group.
    - Deduplicates against NSE via ISIN: returns BSE-exclusive equities as `<TCKR>.BO`
      plus a mapping `{isin: bse_scrip_code}` to enrich dual-listed NSE records.
    """
    existing_nse_isins = existing_nse_isins or {}
    bse_only: Dict[str, BhavcopyEquityRecord] = {}
    isin_to_scrip: Dict[str, str] = {}
    if not csv_text:
        return [], isin_to_scrip

    reader = csv.DictReader(io.StringIO(csv_text))
    for raw_row in reader:
        inst_tp = str(raw_row.get("FinInstrmTp") or "STK").strip().upper()
        if inst_tp != "STK":
            continue
        series = str(raw_row.get("SctySrs") or "").strip().upper()
        if series not in _BSE_EQUITY_SERIES:
            continue

        isin = str(raw_row.get("ISIN") or "").strip().upper() or None
        scrip_code = str(raw_row.get("FinInstrmId") or "").strip() or None
        if isin and scrip_code:
            isin_to_scrip[isin] = scrip_code

        # Skip dual-listed equities already covered cleanly by NSE
        if isin and isin in existing_nse_isins:
            continue

        tckr = str(raw_row.get("TckrSymb") or "").strip().upper()
        if not tckr:
            continue
        symbol = f"{tckr}.BO"
        if not _VALID_SYMBOL_RE.match(symbol):
            continue

        close_p = _safe_float(raw_row.get("ClsPric"))
        if close_p <= 0:
            continue
        open_p = _safe_float(raw_row.get("OpnPric"), close_p) or close_p
        high_p = max(_safe_float(raw_row.get("HghPric"), close_p), open_p, close_p)
        low_p = _safe_float(raw_row.get("LwPric"), close_p) or close_p
        low_p = min(low_p, open_p, close_p)
        prev_c = _safe_float(raw_row.get("PrvsClsgPric"), 0.0)
        vol = _safe_int(raw_row.get("TtlTradgVol"))
        val = _safe_float(raw_row.get("TtlTrfVal"))
        if val <= 0 and vol > 0:
            val = vol * close_p
        name = str(raw_row.get("FinInstrmNm") or tckr).strip()[:250] or tckr

        key = isin or symbol
        bse_only[key] = BhavcopyEquityRecord(
            symbol=symbol,
            name=name,
            exchange="BSE",
            isin=isin,
            series=series,
            bse_scrip_code=scrip_code,
            trade_date=trade_date,
            open=round(open_p, 4),
            high=round(high_p, 4),
            low=round(low_p, 4),
            close=round(close_p, 4),
            prev_close=round(prev_c, 4),
            volume=vol,
            turnover_rs=val,
            delivery_pct=None,
        )

    return list(bse_only.values()), isin_to_scrip


def compute_split_adjustment_factor(db_prev_close: float, exchange_prev_close: float) -> Optional[float]:
    """
    Detect corporate actions (splits/bonuses) by comparing the exchange's adjusted
    `PrvsClsgPric` against the prior stored close. Uses strict >=25% jump bounds
    (`<= 0.75` or `>= 1.85`) so normal ±20% circuit moves, ex-dividends, or
    holiday gaps never falsely trigger historical candle rescaling.
    """
    if db_prev_close <= 0 or exchange_prev_close <= 0:
        return None
    ratio = exchange_prev_close / db_prev_close
    if (ratio <= 0.75 or ratio >= 1.85) and 0.02 <= ratio <= 25.0:
        return ratio
    return None


def _chunked(items: List[dict], size: int) -> Iterable[List[dict]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


SECTOR_DB_FILTERS: Dict[str, Dict[str, Any]] = {
    "BANKING": {
        "keywords": ("bank", "financ", "nbfc", "insurance", "housing", "asset manage", "brok", "fintech", "lending", "credit", "capital market"),
        "min_price": 20.0,
        "min_turnover_cr": 2.0,
    },
    "IT": {
        "keywords": ("information tech", "software", "it ", "computer", "digital", "saas", "bpo", "tech service", "consulting"),
        "min_price": 20.0,
        "min_turnover_cr": 2.0,
    },
    "AUTO": {
        "keywords": ("auto", "vehicle", "motor", "tyre", "tire", "ancillar", "tractor", "battery", "two wheeler"),
        "min_price": 20.0,
        "min_turnover_cr": 2.0,
    },
    "PHARMA": {
        "keywords": ("pharma", "health", "hospital", "diagnostic", "biotech", "drug", "medical", "life science"),
        "min_price": 20.0,
        "min_turnover_cr": 2.0,
    },
    "ENERGY": {
        "keywords": ("energy", "power", "oil", "gas", "petroleum", "refin", "solar", "wind", "renewable", "utility", "coal", "electric"),
        "min_price": 20.0,
        "min_turnover_cr": 2.0,
    },
    "FMCG": {
        "keywords": ("fmcg", "consumer", "food", "beverage", "personal care", "household", "tobacco", "retail", "apparel", "dairy", "paint"),
        "min_price": 20.0,
        "min_turnover_cr": 2.0,
    },
    "METAL": {
        "keywords": ("metal", "steel", "iron", "alumin", "copper", "zinc", "mining", "mineral", "alloy", "pipe"),
        "min_price": 20.0,
        "min_turnover_cr": 2.0,
    },
    "MID_CAP": {
        "market_cap_min": 50_000_000_000,   # ₹5,000 Cr
        "market_cap_max": 250_000_000_000,  # ₹25,000 Cr
        "turnover_min": 12.0,
        "turnover_max": 180.0,
        "min_price": 25.0,
        "min_turnover_cr": 2.0,
    },
    "SMALL_CAP": {
        "market_cap_min": 5_000_000_000,    # ₹500 Cr
        "market_cap_max": 50_000_000_000,   # ₹5,000 Cr
        "turnover_min": 3.0,
        "turnover_max": 35.0,
        "min_price": 20.0,
        "min_turnover_cr": 2.0,
    },
    "MICRO_CAP": {
        "market_cap_min": 0,
        "market_cap_max": 5_000_000_000,    # < ₹500 Cr
        "turnover_min": 1.0,
        "turnover_max": 15.0,
        "min_price": 20.0,
        "min_turnover_cr": 1.0,
    },
}


class BhavcopyService:
    """Async ingestion & local full-market quantitative funnel service."""

    @staticmethod
    async def fetch_day_records(trade_date: date) -> List[BhavcopyEquityRecord]:
        """Download and parse NSE UDiFF, NSE Delivery, and BSE UDiFF for one trading day."""
        ymd = trade_date.strftime("%Y%m%d")
        dmy = trade_date.strftime("%d%m%Y")
        nse_udiff_url = f"https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_{ymd}_F_0000.csv.zip"
        nse_sec_url = f"https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{dmy}.csv"
        bse_udiff_url = f"https://www.bseindia.com/download/BhavCopy/Equity/BhavCopy_BSE_CM_0_0_0_{ymd}_F_0000.csv"

        async def _safe_get(client: httpx.AsyncClient, url: str) -> Optional[httpx.Response]:
            for attempt in range(2):
                try:
                    resp = await client.get(url)
                    if resp.status_code == 200 and resp.content:
                        return resp
                    if resp.status_code in (404, 403):
                        return None
                except Exception:
                    if attempt == 0:
                        await asyncio.sleep(0.4)
            return None

        async with httpx.AsyncClient(headers=_ARCHIVE_HEADERS, timeout=15.0, follow_redirects=True) as client:
            r_nse, r_sec, r_bse = await asyncio.gather(
                _safe_get(client, nse_udiff_url),
                _safe_get(client, nse_sec_url),
                _safe_get(client, bse_udiff_url),
            )

        deliv_map: Dict[str, Any] = {}
        if r_sec is not None:
            try:
                deliv_map = parse_nse_delivery_metrics_csv(r_sec.text)
            except Exception as exc:
                logger.debug(f"[Bhavcopy] Delivery parse skipped for {trade_date}: {exc}")

        nse_by_key: Dict[str, BhavcopyEquityRecord] = {}
        if r_nse is not None:
            try:
                with zipfile.ZipFile(io.BytesIO(r_nse.content)) as zf:
                    csv_name = zf.namelist()[0]
                    nse_text = zf.read(csv_name).decode("utf-8-sig", errors="replace")
                nse_by_key = parse_nse_udiff_csv(nse_text, trade_date, deliv_map=deliv_map)
            except Exception as exc:
                logger.warning(f"[Bhavcopy] NSE UDiFF parse error for {trade_date}: {exc}")

        bse_only_records: List[BhavcopyEquityRecord] = []
        if r_bse is not None:
            try:
                bse_only_records, isin_to_scrip = parse_bse_udiff_csv(r_bse.text, trade_date, existing_nse_isins=nse_by_key)
                for key, rec in nse_by_key.items():
                    if rec.isin and rec.isin in isin_to_scrip:
                        rec.bse_scrip_code = isin_to_scrip[rec.isin]
            except Exception as exc:
                logger.warning(f"[Bhavcopy] BSE UDiFF parse error for {trade_date}: {exc}")

        return list(nse_by_key.values()) + bse_only_records

    @staticmethod
    async def fetch_nse_bulk_block_deals(trade_date: Optional[date] = None) -> Dict[str, Dict[str, float]]:
        """Download and merge NSE daily Bulk & Block Deals CSV archives (12h cached, 0 per-symbol hits, `U-069`)."""
        from backend.core.cache import cache_get, cache_set
        dt = trade_date or date.today()
        ck = f"nse_bulk_block:{dt.isoformat()}"
        cached = await cache_get(ck)
        if isinstance(cached, dict):
            return cached
        merged: Dict[str, Dict[str, float]] = {}
        urls = (
            "https://nsearchives.nseindia.com/content/equities/bulk.csv",
            "https://nsearchives.nseindia.com/content/equities/block.csv",
        )
        try:
            async with httpx.AsyncClient(headers=_ARCHIVE_HEADERS, timeout=6.0, follow_redirects=True) as client:
                resps = await asyncio.gather(*(client.get(u) for u in urls), return_exceptions=True)
            for resp in resps:
                if hasattr(resp, "status_code") and resp.status_code == 200 and resp.text:
                    parsed = parse_nse_bulk_deals_csv(resp.text)
                    for sym, stats in parsed.items():
                        b = merged.setdefault(sym, {"bulk_net_qty": 0, "bulk_net_rs": 0.0})
                        b["bulk_net_qty"] += int(stats.get("bulk_net_qty") or 0)
                        b["bulk_net_rs"] = round(b["bulk_net_rs"] + float(stats.get("bulk_net_rs") or 0.0), 2)
        except Exception as exc:
            logger.debug(f"[Bhavcopy] Bulk/Block deals fetch skipped cleanly: {exc}")
        await cache_set(ck, merged, ttl=43200 if merged else 3600)
        return merged

    @staticmethod
    async def fetch_nse_surveillance_list() -> Dict[str, str]:
        """Download cached NSE ASM/GSM surveillance security list once per 12h (`U-046`)."""
        from backend.core.cache import cache_get, cache_set
        ck = "nse_surveillance_asm_gsm:v1"
        cached = await cache_get(ck)
        if isinstance(cached, dict):
            return cached
        out: Dict[str, str] = {}
        try:
            session = await nse_scraper.get_session()
            for ep in (
                "https://www.nseindia.com/api/report-asm",
                "https://www.nseindia.com/api/report-gsm",
            ):
                try:
                    async with session.get(ep, timeout=5) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            rows = data.get("data", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
                            for r in rows:
                                if not isinstance(r, dict):
                                    continue
                                sym = str(r.get("symbol") or "").strip().upper()
                                if not sym:
                                    continue
                                stg = str(r.get("stage") or r.get("remarks") or ("GSM_STAGE_I" if "gsm" in ep else "STAGE_I")).strip().upper()
                                if "II" in stg or "2" in stg:
                                    norm_s = "GSM_STAGE_II" if "gsm" in ep else "STAGE_II"
                                else:
                                    norm_s = "GSM_STAGE_I" if "gsm" in ep else "STAGE_I"
                                out[f"{sym}.NS"] = norm_s
                except Exception:
                    continue
        except Exception as exc:
            logger.debug(f"[Bhavcopy] Surveillance fetch skipped cleanly: {exc}")
        await cache_set(ck, out, ttl=43200 if out else 3600)
        return out

    @staticmethod
    async def ingest_day(
        db: AsyncSession,
        trade_date: date,
        records: Optional[List[BhavcopyEquityRecord]] = None,
        bulk_map: Optional[Dict[str, Dict[str, float]]] = None,
        surveillance_map: Optional[Dict[str, str]] = None,
    ) -> dict:
        """
        Persist one trading day's NSE + BSE Bhavcopy records into `stocks` and `candles`
        with automatic split/bonus price adjustment and bulk SQL efficiency.
        """
        if records is None:
            records = await BhavcopyService.fetch_day_records(trade_date)
        if not records:
            return {"trade_date": trade_date.isoformat(), "stocks_upserted": 0, "candles_upserted": 0, "splits_adjusted": 0}

        # Canonical EOD bar timestamp: 10:00 UTC == 15:30 IST market close
        bar_ts = datetime(trade_date.year, trade_date.month, trade_date.day, 10, 0, 0, tzinfo=timezone.utc)
        date_str = trade_date.isoformat()

        # Fetch existing stock close & last bhavcopy date cleanly (narrow columns only -> minimal Postgres/Neon egress)
        existing_rows = (
            await db.execute(
                select(Stock.symbol, Stock.last_close, Stock.last_bhavcopy_date, Stock.avg_turnover_cr, Stock.delivery_pct)
            )
        ).all()
        existing_map = {r[0]: (r[1], r[2], r[3], r[4]) for r in existing_rows}

        bind = db.get_bind() if hasattr(db, "get_bind") else getattr(db, "bind", None)
        dialect = bind.dialect.name if bind is not None else "postgresql"
        splits_adjusted = 0

        # Check corporate-action continuity ONLY across consecutive sessions (1..5 calendar days)
        for rec in records:
            prev_info = existing_map.get(rec.symbol)
            if not prev_info:
                continue
            prev_close_db, prev_date_str, _, _ = prev_info
            if prev_close_db and prev_date_str and date_str > str(prev_date_str) and rec.prev_close > 0:
                try:
                    day_gap = (trade_date - date.fromisoformat(str(prev_date_str))).days
                except ValueError:
                    day_gap = 999
                if 1 <= day_gap <= 5:
                    factor = compute_split_adjustment_factor(float(prev_close_db), rec.prev_close)
                    if factor is not None:
                        await db.execute(
                            text(
                                "UPDATE candles "
                                "SET open = open * :f, high = high * :f, low = low * :f, close = close * :f, "
                                "volume = CAST(volume / :f AS BIGINT) "
                                "WHERE symbol = :sym AND timeframe = '1d' AND timestamp < :ts"
                            ),
                            {"f": factor, "sym": rec.symbol, "ts": bar_ts},
                        )
                        splits_adjusted += 1
                        logger.info(f"[Bhavcopy] Corporate action adjusted for {rec.symbol} on {date_str}: factor={factor:.4f}")

        now_utc = datetime.now(timezone.utc)
        stock_payloads: List[dict] = []
        candle_payloads: List[dict] = []
        delivery_payloads: List[dict] = []
        bulk_lookup = bulk_map or {}
        surv_lookup = surveillance_map or {}

        for rec in records:
            turnover_cr = round(rec.turnover_rs / 10_000_000.0, 4) if rec.turnover_rs > 0 else 0.0
            prev_info = existing_map.get(rec.symbol)
            prev_close_db = prev_info[0] if prev_info else None
            prev_date_str = str(prev_info[1]) if (prev_info and prev_info[1]) else None
            prev_avg = float(prev_info[2]) if (prev_info and prev_info[2] is not None) else None
            prev_deliv = prev_info[3] if prev_info else None

            is_newer_or_equal = not prev_date_str or date_str >= prev_date_str
            # Exponential smoothing of 20D turnover in Crores without expensive historical scans
            smoothed_turnover = round((prev_avg * 0.90) + (turnover_cr * 0.10), 4) if prev_avg is not None else turnover_cr
            is_t2t_flag = rec.series in {"BE", "BZ", "T", "XT"}
            surv_stage = surv_lookup.get(rec.symbol)
            deliv_qty_val = rec.delivery_qty
            deliv_val_rs = round(float(deliv_qty_val) * float(rec.close), 2) if (deliv_qty_val and deliv_qty_val > 0) else None
            b_stats = bulk_lookup.get(rec.symbol) or {}

            stock_payloads.append({
                "symbol": rec.symbol,
                "name": rec.name,
                "exchange": rec.exchange,
                "isin": rec.isin,
                "bse_scrip_code": rec.bse_scrip_code,
                "series": rec.series,
                "last_close": rec.close if is_newer_or_equal else (float(prev_close_db) if prev_close_db is not None else rec.close),
                "delivery_pct": rec.delivery_pct if is_newer_or_equal else prev_deliv,
                "delivery_qty": deliv_qty_val if is_newer_or_equal else None,
                "delivery_value_rs": deliv_val_rs if is_newer_or_equal else None,
                "surveillance_stage": surv_stage,
                "is_t2t": is_t2t_flag,
                "avg_turnover_cr": smoothed_turnover if is_newer_or_equal else (prev_avg if prev_avg is not None else turnover_cr),
                "last_bhavcopy_date": date_str if is_newer_or_equal else prev_date_str,
                "is_active": True,
                "updated_at": now_utc,
            })
            candle_payloads.append({
                "symbol": rec.symbol,
                "timeframe": "1d",
                "timestamp": bar_ts,
                "open": Decimal(str(round(rec.open, 4))),
                "high": Decimal(str(round(rec.high, 4))),
                "low": Decimal(str(round(rec.low, 4))),
                "close": Decimal(str(round(rec.close, 4))),
                "volume": int(rec.volume),
            })
            delivery_payloads.append({
                "symbol": rec.symbol,
                "trade_date": trade_date,
                "close": round(rec.close, 4),
                "volume": int(rec.volume),
                "delivery_qty": deliv_qty_val,
                "delivery_pct": rec.delivery_pct,
                "delivery_value_rs": deliv_val_rs,
                "turnover_rs": round(rec.turnover_rs, 2) if rec.turnover_rs else None,
                "series": rec.series,
                "is_t2t": is_t2t_flag,
                "asm_gsm_stage": surv_stage,
                "bulk_net_qty": int(b_stats["bulk_net_qty"]) if "bulk_net_qty" in b_stats else None,
                "bulk_net_rs": float(b_stats["bulk_net_rs"]) if "bulk_net_rs" in b_stats else None,
                "created_at": now_utc,
            })

        has_delivery_table = False
        try:
            if dialect != "postgresql":
                chk = (
                    await db.execute(
                        text("SELECT name FROM sqlite_master WHERE type='table' AND name='stock_delivery_daily'")
                    )
                ).scalar_one_or_none()
                has_delivery_table = chk is not None
            else:
                chk = (await db.execute(text("SELECT to_regclass('public.stock_delivery_daily')"))).scalar_one_or_none()
                has_delivery_table = chk is not None
        except Exception:
            has_delivery_table = False

        if dialect == "postgresql":
            for chunk in _chunked(stock_payloads, 500):
                stmt = pg_insert(Stock).values(chunk)
                stmt = stmt.on_conflict_do_update(
                    index_elements=["symbol"],
                    set_={
                        "name": stmt.excluded.name,
                        "exchange": stmt.excluded.exchange,
                        "isin": stmt.excluded.isin,
                        "bse_scrip_code": stmt.excluded.bse_scrip_code,
                        "series": stmt.excluded.series,
                        "last_close": stmt.excluded.last_close,
                        "delivery_pct": stmt.excluded.delivery_pct,
                        "delivery_qty": stmt.excluded.delivery_qty,
                        "delivery_value_rs": stmt.excluded.delivery_value_rs,
                        "surveillance_stage": stmt.excluded.surveillance_stage,
                        "is_t2t": stmt.excluded.is_t2t,
                        "avg_turnover_cr": stmt.excluded.avg_turnover_cr,
                        "last_bhavcopy_date": stmt.excluded.last_bhavcopy_date,
                        "is_active": True,
                        "updated_at": stmt.excluded.updated_at,
                    },
                )
                await db.execute(stmt)

            for chunk in _chunked(candle_payloads, 500):
                c_stmt = pg_insert(Candle).values(chunk)
                c_stmt = c_stmt.on_conflict_do_update(
                    index_elements=["symbol", "timeframe", "timestamp"],
                    set_={
                        "open": c_stmt.excluded.open,
                        "high": c_stmt.excluded.high,
                        "low": c_stmt.excluded.low,
                        "close": c_stmt.excluded.close,
                        "volume": c_stmt.excluded.volume,
                    },
                )
                await db.execute(c_stmt)

            if has_delivery_table:
                for chunk in _chunked(delivery_payloads, 500):
                    d_stmt = pg_insert(StockDeliveryDaily).values(chunk)
                    d_stmt = d_stmt.on_conflict_do_update(
                        index_elements=["symbol", "trade_date"],
                        set_={
                            "close": d_stmt.excluded.close,
                            "volume": d_stmt.excluded.volume,
                            "delivery_qty": d_stmt.excluded.delivery_qty,
                            "delivery_pct": d_stmt.excluded.delivery_pct,
                            "delivery_value_rs": d_stmt.excluded.delivery_value_rs,
                            "turnover_rs": d_stmt.excluded.turnover_rs,
                            "series": d_stmt.excluded.series,
                            "is_t2t": d_stmt.excluded.is_t2t,
                            "asm_gsm_stage": d_stmt.excluded.asm_gsm_stage,
                            "bulk_net_qty": d_stmt.excluded.bulk_net_qty,
                            "bulk_net_rs": d_stmt.excluded.bulk_net_rs,
                        },
                    )
                    await db.execute(d_stmt)
        else:
            # SQLite-safe upsert path for automated unit & DR tests
            from sqlalchemy.dialects.sqlite import insert as sqlite_insert

            for chunk in _chunked(stock_payloads, 200):
                stmt = sqlite_insert(Stock).values(chunk)
                stmt = stmt.on_conflict_do_update(
                    index_elements=["symbol"],
                    set_={
                        "name": stmt.excluded.name,
                        "exchange": stmt.excluded.exchange,
                        "isin": stmt.excluded.isin,
                        "bse_scrip_code": stmt.excluded.bse_scrip_code,
                        "series": stmt.excluded.series,
                        "last_close": stmt.excluded.last_close,
                        "delivery_pct": stmt.excluded.delivery_pct,
                        "delivery_qty": stmt.excluded.delivery_qty,
                        "delivery_value_rs": stmt.excluded.delivery_value_rs,
                        "surveillance_stage": stmt.excluded.surveillance_stage,
                        "is_t2t": stmt.excluded.is_t2t,
                        "avg_turnover_cr": stmt.excluded.avg_turnover_cr,
                        "last_bhavcopy_date": stmt.excluded.last_bhavcopy_date,
                        "is_active": True,
                        "updated_at": stmt.excluded.updated_at,
                    },
                )
                await db.execute(stmt)

            for chunk in _chunked(candle_payloads, 200):
                c_stmt = sqlite_insert(Candle).values(chunk)
                c_stmt = c_stmt.on_conflict_do_update(
                    index_elements=["symbol", "timeframe", "timestamp"],
                    set_={
                        "open": c_stmt.excluded.open,
                        "high": c_stmt.excluded.high,
                        "low": c_stmt.excluded.low,
                        "close": c_stmt.excluded.close,
                        "volume": c_stmt.excluded.volume,
                    },
                )
                await db.execute(c_stmt)

            if has_delivery_table:
                for chunk in _chunked(delivery_payloads, 200):
                    d_stmt = sqlite_insert(StockDeliveryDaily).values(chunk)
                    d_stmt = d_stmt.on_conflict_do_update(
                        index_elements=["symbol", "trade_date"],
                        set_={
                            "close": d_stmt.excluded.close,
                            "volume": d_stmt.excluded.volume,
                            "delivery_qty": d_stmt.excluded.delivery_qty,
                            "delivery_pct": d_stmt.excluded.delivery_pct,
                            "delivery_value_rs": d_stmt.excluded.delivery_value_rs,
                            "turnover_rs": d_stmt.excluded.turnover_rs,
                            "series": d_stmt.excluded.series,
                            "is_t2t": d_stmt.excluded.is_t2t,
                            "asm_gsm_stage": d_stmt.excluded.asm_gsm_stage,
                            "bulk_net_qty": d_stmt.excluded.bulk_net_qty,
                            "bulk_net_rs": d_stmt.excluded.bulk_net_rs,
                        },
                    )
                    await db.execute(d_stmt)

        await db.commit()
        return {
            "trade_date": date_str,
            "stocks_upserted": len(stock_payloads),
            "candles_upserted": len(candle_payloads),
            "delivery_rows_upserted": len(delivery_payloads) if has_delivery_table else 0,
            "splits_adjusted": splits_adjusted,
        }

    @staticmethod
    async def fetch_fo_bhavcopy_csv(trade_date: date) -> Optional[str]:
        """Download NSE F&O UDiFF Bhavcopy ZIP (1 HTTP request/day) cleanly using Chrome UA (`U-173`)."""
        ymd = trade_date.strftime("%Y%m%d")
        mon_up = trade_date.strftime("%b").upper()
        yy = trade_date.strftime("%Y")
        dmy_mon = trade_date.strftime("%d%b%Y").upper()
        urls = (
            f"https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_{ymd}_F_0000.csv.zip",
            f"https://nsearchives.nseindia.com/content/historical/DERIVATIVES/{yy}/{mon_up}/fo{dmy_mon}bhav.csv.zip",
        )
        try:
            async with httpx.AsyncClient(headers=_ARCHIVE_HEADERS, timeout=18.0, follow_redirects=True) as client:
                for u in urls:
                    try:
                        resp = await client.get(u)
                        if resp.status_code == 200 and resp.content:
                            with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
                                csv_name = zf.namelist()[0]
                                return zf.read(csv_name).decode("utf-8-sig", errors="replace")
                    except Exception:
                        continue
        except Exception as exc:
            logger.debug(f"[FO Bhavcopy] Download skipped for {trade_date}: {exc}")
        return None

    @staticmethod
    async def ingest_fo_day(
        db: AsyncSession,
        trade_date: date,
        csv_text: Optional[str] = None,
        mwpl_map: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> dict:
        """Parse and persist daily NSE FO Bhavcopy Futures, Options Summary (incl. ATM IV), MWPL Ban, and Lot Sizes (`U-173`, `U-143`, `U-156`)."""
        if csv_text is None:
            csv_text = await BhavcopyService.fetch_fo_bhavcopy_csv(trade_date)
        if not csv_text:
            return {"trade_date": trade_date.isoformat(), "futures_upserted": 0, "options_upserted": 0, "lots_synced": 0}

        if mwpl_map is None:
            try:
                ban_data = await nse_scraper.fetch_fno_ban_and_mwpl()
                mwpl_map = ban_data.get("mwpl_map") or {}
            except Exception:
                mwpl_map = {}

        parsed = parse_nse_fo_bhavcopy_full_csv(csv_text, trade_date)
        fut_bars = parsed.get("futures_bars") or []
        opt_rows = parsed.get("options_summary") or []
        lot_sizes = parsed.get("lot_sizes") or {}

        for row in fut_bars:
            m_info = (mwpl_map or {}).get(row["underlying"]) or {}
            if m_info:
                row["mwpl"] = int(m_info.get("mwpl") or 0) or None
                row["mwpl_used_pct"] = float(m_info.get("mwpl_used_pct") or 0.0)
            else:
                row.setdefault("mwpl", None)
                row.setdefault("mwpl_used_pct", None)

        bind = db.get_bind() if hasattr(db, "get_bind") else getattr(db, "bind", None)
        dialect = bind.dialect.name if bind is not None else "postgresql"
        ins = pg_insert if dialect == "postgresql" else None
        if ins is None:
            from sqlalchemy.dialects.sqlite import insert as ins

        now_utc = datetime.now(timezone.utc)
        for chunk in _chunked([{**r, "created_at": now_utc} for r in fut_bars], 300):
            stmt = ins(FuturesDailyBar).values(chunk)
            stmt = stmt.on_conflict_do_update(
                index_elements=["underlying", "expiry_date", "trade_date"],
                set_={
                    "instrument": stmt.excluded.instrument,
                    "expiry_rank": stmt.excluded.expiry_rank,
                    "close": stmt.excluded.close,
                    "settle_price": stmt.excluded.settle_price,
                    "oi": stmt.excluded.oi,
                    "chg_oi": stmt.excluded.chg_oi,
                    "contracts": stmt.excluded.contracts,
                    "turnover_rs": stmt.excluded.turnover_rs,
                    "lot_size": stmt.excluded.lot_size,
                    "mwpl": stmt.excluded.mwpl,
                    "mwpl_used_pct": stmt.excluded.mwpl_used_pct,
                },
            )
            await db.execute(stmt)

        for chunk in _chunked([{**r, "created_at": now_utc} for r in opt_rows], 300):
            o_stmt = ins(OptionIvHistory).values(chunk)
            o_stmt = o_stmt.on_conflict_do_update(
                index_elements=["symbol", "trade_date"],
                set_={
                    "atm_iv": o_stmt.excluded.atm_iv,
                    "pcr_oi": o_stmt.excluded.pcr_oi,
                    "pcr_vol": o_stmt.excluded.pcr_vol,
                    "call_wall": o_stmt.excluded.call_wall,
                    "put_wall": o_stmt.excluded.put_wall,
                    "max_pain": o_stmt.excluded.max_pain,
                },
            )
            await db.execute(o_stmt)

        lot_payloads: List[dict] = []
        seen_sym: set[str] = set()
        for sym_k, lot_val in lot_sizes.items():
            if not (sym_k.endswith(".NS") or sym_k.startswith("^")):
                continue
            if sym_k in seen_sym:
                continue
            seen_sym.add(sym_k)
            lot_payloads.append({
                "symbol": sym_k,
                "underlying": sym_k.replace(".NS", "").replace("^", ""),
                "instrument_type": "FUTIDX" if sym_k.startswith("^") else "FUTSTK",
                "lot_size": int(lot_val),
                "exchange": "NSE",
                "effective_month": trade_date.strftime("%Y-%m"),
                "updated_at": now_utc,
            })

        for chunk in _chunked(lot_payloads, 200):
            l_stmt = ins(FnoLotMaster).values(chunk)
            l_stmt = l_stmt.on_conflict_do_update(
                index_elements=["symbol"],
                set_={
                    "lot_size": l_stmt.excluded.lot_size,
                    "effective_month": l_stmt.excluded.effective_month,
                    "updated_at": l_stmt.excluded.updated_at,
                },
            )
            await db.execute(l_stmt)

        await db.commit()
        return {
            "trade_date": trade_date.isoformat(),
            "futures_upserted": len(fut_bars),
            "options_upserted": len(opt_rows),
            "lots_synced": len(lot_payloads),
        }

    @staticmethod
    async def get_delivery_zscore_map(
        db: Optional[AsyncSession],
        symbols: List[str],
    ) -> Dict[str, Dict[str, Any]]:
        """
        Compute 20D Z-score of delivery rupee value + 5D net institutional bulk deal flow (`U-054`, `U-069`)
        from `stock_delivery_daily` in a single batch query.
        """
        out: Dict[str, Dict[str, Any]] = {}
        if not symbols or db is None:
            return out
        try:
            since_d = date.today() - timedelta(days=45)
            rows = (
                await db.execute(
                    select(
                        StockDeliveryDaily.symbol,
                        StockDeliveryDaily.trade_date,
                        StockDeliveryDaily.delivery_pct,
                        StockDeliveryDaily.delivery_value_rs,
                        StockDeliveryDaily.is_t2t,
                        StockDeliveryDaily.asm_gsm_stage,
                        StockDeliveryDaily.bulk_net_qty,
                        StockDeliveryDaily.bulk_net_rs,
                    )
                    .where(StockDeliveryDaily.symbol.in_(symbols), StockDeliveryDaily.trade_date >= since_d)
                    .order_by(StockDeliveryDaily.symbol, StockDeliveryDaily.trade_date)
                )
            ).all()
            grouped: Dict[str, list] = {}
            for r in rows:
                grouped.setdefault(r[0], []).append(r)

            for sym, srows in grouped.items():
                latest = srows[-1]
                dvals = [float(x[3]) for x in srows if x[3] is not None and x[3] > 0]
                deliv_z = 0.0
                if len(dvals) >= 6:
                    hist = np.array(dvals[:-1], dtype=np.float64)
                    sd = float(np.std(hist))
                    if sd > 1.0:
                        deliv_z = round((float(dvals[-1]) - float(np.mean(hist))) / sd, 3)
                bulk_5d_rs = sum(float(x[7] or 0.0) for x in srows[-5:])
                out[sym] = {
                    "delivery_pct": float(latest[2]) if latest[2] is not None else None,
                    "delivery_value_z": deliv_z,
                    "is_t2t": bool(latest[4]),
                    "surveillance_stage": latest[5],
                    "bulk_net_5d_rs": round(bulk_5d_rs, 2),
                }
        except Exception as exc:
            logger.debug(f"[Bhavcopy] get_delivery_zscore_map skipped cleanly: {exc}")
        return out

    @staticmethod
    async def get_futures_db_context(
        db: Optional[AsyncSession],
        symbols: List[str],
    ) -> Dict[str, Dict[str, Any]]:
        """
        Build live-calibrated Futures contract context (`futures_price`, `near_oi`, `next_oi`,
        `oi_change_pct`, `oi_3d_pct`, `oi_5d_pct`, `oi_intensity_ratio`, `rollover_pct`,
        `rollover_spread`, `lot_size`) from `futures_daily_bars` (`U-173`..`U-177`).
        """
        out: Dict[str, Dict[str, Any]] = {}
        if not symbols or db is None:
            return out
        try:
            since_d = date.today() - timedelta(days=40)
            rows = (
                await db.execute(
                    select(
                        FuturesDailyBar.underlying,
                        FuturesDailyBar.trade_date,
                        FuturesDailyBar.expiry_rank,
                        FuturesDailyBar.close,
                        FuturesDailyBar.oi,
                        FuturesDailyBar.chg_oi,
                        FuturesDailyBar.lot_size,
                        FuturesDailyBar.mwpl_used_pct,
                    )
                    .where(FuturesDailyBar.underlying.in_(symbols), FuturesDailyBar.trade_date >= since_d)
                    .order_by(FuturesDailyBar.underlying, FuturesDailyBar.trade_date, FuturesDailyBar.expiry_rank)
                )
            ).all()

            by_sym_date: Dict[str, Dict[date, Dict[int, dict]]] = {}
            for u, td, rank, cls, oi, chg_oi, lot, mwpl in rows:
                by_sym_date.setdefault(u, {}).setdefault(td, {})[int(rank)] = {
                    "close": float(cls),
                    "oi": int(oi or 0),
                    "chg_oi": int(chg_oi or 0),
                    "lot_size": lot,
                    "mwpl_used_pct": float(mwpl or 0.0),
                }

            for sym, dmap in by_sym_date.items():
                dates_sorted = sorted(dmap.keys())
                if not dates_sorted:
                    continue
                latest_d = dates_sorted[-1]
                ranks_latest = dmap[latest_d]
                near_now = ranks_latest.get(1)
                if not near_now:
                    continue
                next_now = ranks_latest.get(2)
                near_oi = near_now["oi"]
                next_oi = next_now["oi"] if next_now else 0
                prev_oi = max(1, near_oi - near_now["chg_oi"])
                oi_1d_pct = round((near_now["chg_oi"] / prev_oi) * 100.0, 2) if near_oi > 0 else 0.0

                near_hist = [dmap[d][1] for d in dates_sorted if 1 in dmap[d]]
                oi_3d_pct = oi_1d_pct
                if len(near_hist) >= 4 and near_hist[-4]["oi"] > 0:
                    oi_3d_pct = round(((near_oi - near_hist[-4]["oi"]) / near_hist[-4]["oi"]) * 100.0, 2)
                oi_5d_pct = oi_3d_pct
                if len(near_hist) >= 6 and near_hist[-6]["oi"] > 0:
                    oi_5d_pct = round(((near_oi - near_hist[-6]["oi"]) / near_hist[-6]["oi"]) * 100.0, 2)

                abs_deltas = [abs(h["chg_oi"]) for h in near_hist[:-1]]
                avg_abs_delta = float(np.mean(abs_deltas[-20:])) if abs_deltas else 0.0
                oi_intensity = round(abs(near_now["chg_oi"]) / avg_abs_delta, 2) if avg_abs_delta > 0 else 1.0

                tot_oi = near_oi + next_oi
                rollover_pct = round((next_oi / tot_oi) * 100.0, 2) if tot_oi > 0 and next_now else 0.0
                rollover_spread = round(next_now["close"] - near_now["close"], 2) if next_now else 0.0

                out[sym] = {
                    "futures_price": near_now["close"],
                    "near_oi": near_oi,
                    "next_oi": next_oi if next_now else None,
                    "oi_change_pct": oi_1d_pct,
                    "oi_3d_pct": oi_3d_pct,
                    "oi_5d_pct": oi_5d_pct,
                    "oi_intensity_ratio": oi_intensity,
                    "rollover_pct": rollover_pct,
                    "rollover_spread": rollover_spread,
                    "lot_size": near_now["lot_size"],
                    "mwpl_used_pct": near_now["mwpl_used_pct"],
                }
        except Exception as exc:
            logger.debug(f"[Bhavcopy] get_futures_db_context skipped cleanly: {exc}")
        return out

    @staticmethod
    async def sync_recent_bhavcopy(
        max_trading_days: int = 5,
        pace_seconds: float = 0.75,
        force_reingest: bool = False,
    ) -> dict:
        """
        Ensure recent trading days' NSE+BSE Bhavcopy bars are populated in DB cleanly.
        Uses narrow SQL existence checks to skip days already ingested unless `force_reingest=True`.
        """
        async with AsyncSessionLocal() as db:
            # Find dates that already hold full-market Bhavcopy rows (>= 500 symbols/day,
            # so 50-stock watchlist ingestion never masks missing full-exchange Bhavcopy).
            existing_dates = set()
            if force_reingest:
                await db.execute(text("UPDATE stocks SET last_bhavcopy_date = NULL WHERE last_bhavcopy_date IS NOT NULL"))
                await db.commit()
            else:
                cutoff = datetime.now(timezone.utc) - timedelta(days=max(15, int(max_trading_days * 1.8)))
                rows = (
                    await db.execute(
                        select(Candle.timestamp)
                        .where(Candle.timeframe == "1d", Candle.timestamp >= cutoff)
                        .group_by(Candle.timestamp)
                        .having(func.count(Candle.symbol) >= 500)
                    )
                ).scalars().all()
                existing_dates = {dt.date() if hasattr(dt, "date") else dt for dt in rows}

            # Candidate recent trading days (chronological oldest -> newest so split continuity runs forward!)
            candidates: List[date] = []
            cursor = date.today()
            lookback_cap = max_trading_days * 2 + 15
            for _ in range(lookback_cap):
                if nse_scraper.is_trading_day(cursor):
                    candidates.append(cursor)
                    if len(candidates) >= max_trading_days:
                        break
                cursor -= timedelta(days=1)

            candidates.reverse()
            # Fetch cached market-wide bulk/block deals & surveillance list (<= 3 requests total, 12h cached)
            bulk_map, surv_map = await asyncio.gather(
                BhavcopyService.fetch_nse_bulk_block_deals(candidates[-1] if candidates else date.today()),
                BhavcopyService.fetch_nse_surveillance_list(),
            )
            synced = []
            fo_synced = []
            for d in candidates:
                if force_reingest or d not in existing_dates:
                    is_latest = bool(candidates and d == candidates[-1])
                    res = await BhavcopyService.ingest_day(
                        db,
                        d,
                        bulk_map=bulk_map if is_latest else None,
                        surveillance_map=surv_map if is_latest else None,
                    )
                    if res["candles_upserted"] > 0:
                        synced.append(res)
                # Ensure FO Bhavcopy & Lot sizes are also synced for recent days if missing
                fo_exists = (
                    await db.execute(
                        select(FuturesDailyBar.underlying).where(FuturesDailyBar.trade_date == d).limit(1)
                    )
                ).scalar_one_or_none()
                if force_reingest or fo_exists is None:
                    fo_res = await BhavcopyService.ingest_fo_day(db, d)
                    if fo_res["futures_upserted"] > 0:
                        fo_synced.append(fo_res)
                if pace_seconds > 0:
                    await asyncio.sleep(pace_seconds)

            return {
                "checked_days": len(candidates),
                "days_ingested": len(synced),
                "fo_days_ingested": len(fo_synced),
                "details": synced,
                "fo_details": fo_synced,
            }

    @staticmethod
    async def run_local_vectorized_funnel(
        limit: int = 45,
        min_price: float = 20.0,
        min_turnover_cr: float = 2.0,
        min_bars: int = 60,
        mode: str = "LIQUID_MOMENTUM",
        sector_filter: Optional[str] = None,
        seed_symbols: Optional[List[str]] = None,
        meta_out: Optional[Dict[str, Any]] = None,
    ) -> Tuple[List[dict], Dict[str, List[dict]]]:
        """
        Stages 1 & 2 of the Full-Market or Full-Sector NSE + BSE Funnel (ZERO external API calls):
        - Stage 1: Narrow SQL liquidity (+ optional sector/cap) filter on `stocks`.
        - Stage 2: Single batched query loading daily bars for filtered symbols, followed by
          vectorized NumPy scoring (`LIQUID_MOMENTUM` or `HIGH_PROFIT_NEAR_BEST_BUY`) to shortlist
          Top `limit` setups along with pre-hydrated candle slices for Stage 3.
        Populates `meta_out` when supplied while preserving the `(shortlisted, candles_by_sym)` return contract.
        """
        norm_sec = str(sector_filter or "").upper().strip()
        seed_clean = [s.strip().upper() for s in (seed_symbols or []) if s and s.strip()]
        sec_cfg = SECTOR_DB_FILTERS.get(norm_sec) if norm_sec else None
        eff_min_price = float(sec_cfg["min_price"]) if (sec_cfg and min_price == 20.0) else float(min_price)
        eff_min_to = float(sec_cfg["min_turnover_cr"]) if (sec_cfg and min_turnover_cr == 2.0) else float(min_turnover_cr)

        sector_clause = None
        if norm_sec:
            match_terms = []
            if seed_clean:
                match_terms.append(Stock.symbol.in_(seed_clean))
            if sec_cfg:
                kws = sec_cfg.get("keywords") or ()
                for kw in kws:
                    match_terms.append(Stock.sector.ilike(f"%{kw}%"))
                    match_terms.append(Stock.industry.ilike(f"%{kw}%"))
                if "market_cap_min" in sec_cfg and "market_cap_max" in sec_cfg:
                    m_min = int(sec_cfg["market_cap_min"])
                    m_max = int(sec_cfg["market_cap_max"])
                    if m_min > 0:
                        match_terms.append(and_(Stock.market_cap.is_not(None), Stock.market_cap >= m_min, Stock.market_cap < m_max))
                    else:
                        match_terms.append(and_(Stock.market_cap.is_not(None), Stock.market_cap > 0, Stock.market_cap < m_max))
                if "turnover_min" in sec_cfg and "turnover_max" in sec_cfg:
                    match_terms.append(
                        and_(
                            Stock.market_cap.is_(None),
                            Stock.avg_turnover_cr >= float(sec_cfg["turnover_min"]),
                            Stock.avg_turnover_cr <= float(sec_cfg["turnover_max"]),
                        )
                    )
            if match_terms:
                sector_clause = or_(*match_terms)

        async with AsyncSessionLocal() as db:
            total_universe_count = 0
            if meta_out is not None:
                count_stmt = select(func.count(Stock.symbol)).where(Stock.is_active.is_(True))
                if sector_clause is not None:
                    count_stmt = count_stmt.where(sector_clause)
                total_universe_count = int((await db.execute(count_stmt)).scalar() or 0)

            where_clauses = [
                Stock.is_active.is_(True),
                Stock.last_close >= eff_min_price,
            ]
            if norm_sec and seed_clean:
                where_clauses.append(
                    or_(Stock.avg_turnover_cr >= eff_min_to, Stock.symbol.in_(seed_clean))
                )
            else:
                where_clauses.append(Stock.avg_turnover_cr >= eff_min_to)
            if sector_clause is not None:
                where_clauses.append(sector_clause)

            stock_rows = (
                await db.execute(
                    select(
                        Stock.symbol,
                        Stock.name,
                        Stock.exchange,
                        Stock.delivery_pct,
                        Stock.avg_turnover_cr,
                        Stock.last_close,
                    ).where(*where_clauses)
                )
            ).all()

            if not stock_rows:
                if meta_out is not None:
                    meta_out.update({
                        "sector_universe_total": max(total_universe_count, len(seed_clean)),
                        "passed_liquidity": 0,
                        "scored_count": 0,
                        "shortlisted_count": 0,
                        "source": "bhavcopy_local_db",
                    })
                return [], {}

            meta_by_sym = {
                r[0]: {
                    "symbol": r[0],
                    "name": r[1],
                    "exchange": r[2],
                    "delivery_pct": float(r[3]) if r[3] is not None else 0.0,
                    "avg_turnover_cr": float(r[4]) if r[4] is not None else 0.0,
                    "last_close": float(r[5]) if r[5] is not None else 0.0,
                }
                for r in stock_rows
            }
            sym_list = list(meta_by_sym.keys())

            # Single indexed batch query over ~380 calendar days (~250+ trading bars)
            since_ts = datetime.now(timezone.utc) - timedelta(days=390)
            candle_rows = (
                await db.execute(
                    select(
                        Candle.symbol,
                        Candle.timestamp,
                        Candle.open,
                        Candle.high,
                        Candle.low,
                        Candle.close,
                        Candle.volume,
                    )
                    .where(
                        Candle.timeframe == "1d",
                        Candle.timestamp >= since_ts,
                        Candle.symbol.in_(sym_list),
                    )
                    .order_by(Candle.symbol, Candle.timestamp)
                )
            ).all()

        grouped: Dict[str, List[dict]] = {}
        for sym, ts, o, h, l, c, v in candle_rows:
            grouped.setdefault(sym, []).append({
                "timestamp": ts.isoformat() if hasattr(ts, "isoformat") else str(ts),
                "open": float(o),
                "high": float(h),
                "low": float(l),
                "close": float(c),
                "volume": int(v),
            })

        def _score_universe_sync() -> List[dict]:
            ranked_out: List[dict] = []
            high_profit_mode = str(mode or "").upper() == "HIGH_PROFIT_NEAR_BEST_BUY"
            for sym, candles in grouped.items():
                if len(candles) < min_bars:
                    continue
                closes = np.fromiter((c["close"] for c in candles), dtype=np.float64, count=len(candles))
                highs = np.fromiter((c["high"] for c in candles), dtype=np.float64, count=len(candles))
                lows = np.fromiter((c["low"] for c in candles), dtype=np.float64, count=len(candles))
                vols = np.fromiter((c["volume"] for c in candles), dtype=np.float64, count=len(candles))
                if len(closes) < min_bars or closes[-1] <= 0:
                    continue

                last_c = float(closes[-1])
                ema21 = float(_ema_last(closes, 21))
                ema50 = float(_ema_last(closes, 50))
                ema200 = float(_ema_last(closes, min(200, len(closes))))
                rsi14 = float(_rsi14_last(closes))

                avg_vol20 = float(np.mean(vols[-21:-1])) if len(vols) >= 21 else float(np.mean(vols))
                vol_ratio = float(vols[-1] / avg_vol20) if avg_vol20 > 0 else 1.0
                ret20 = ((last_c / float(closes[-21])) - 1.0) * 100.0 if len(closes) >= 21 and closes[-21] > 0 else 0.0

                meta = meta_by_sym[sym]
                deliv = meta["delivery_pct"]

                if high_profit_mode:
                    # Reject deep broken downtrends (falling knives); require primary trend or base stabilization
                    if last_c < ema200 * 0.94 or last_c < ema50 * 0.92:
                        continue
                    # Run unified DataIntegrityGate (median liquidity, circuit lock, MAD volatility, spike check)
                    from backend.services.data_integrity import assess_ohlcv_integrity
                    hygiene = assess_ohlcv_integrity(
                        candles,
                        symbol=sym,
                        avg_turnover_cr=meta["avg_turnover_cr"],
                        require_liquidity_check=True,
                    )
                    if not hygiene.is_tradable:
                        continue

                    tr_slice = highs[-15:] - lows[-15:]
                    atr_est = max(float(np.mean(tr_slice)) if len(tr_slice) > 0 else last_c * 0.02, last_c * 0.015)
                    swing_hi = float(np.max(highs[-20:])) if len(highs) >= 20 else last_c * 1.05
                    swing_lo = float(np.min(lows[-20:])) if len(lows) >= 20 else last_c * 0.95

                    atr_safe = min(atr_est, last_c * 0.06)
                    swing_hi_safe = min(swing_hi, last_c * 1.45)
                    swing_lo_safe = max(swing_lo, last_c * 0.70)
                    best_buy_proxy = max(ema21, ema50 * 0.99) if ema21 > 0 else last_c
                    dist_best_buy_pct = ((last_c - best_buy_proxy) / best_buy_proxy) * 100.0 if best_buy_proxy > 0 else 0.0
                    proj_target = max(swing_hi_safe + 0.35 * (swing_hi_safe - swing_lo_safe), best_buy_proxy + 2.8 * atr_safe)
                    est_upside_pct = min(28.0, max(0.0, ((proj_target - last_c) / last_c) * 100.0))

                    score = 35.0
                    if ema50 > ema200:
                        score += 14.0
                    # Highest reward when CMP is at, below, or approaching Best Buy (+0.3..+3.5% Pre-Buy zone)
                    if -3.5 <= dist_best_buy_pct <= 0.0:
                        score += 24.0
                    elif 0.0 < dist_best_buy_pct <= 1.2:
                        score += 17.0
                    elif 1.2 < dist_best_buy_pct <= 3.5:
                        score += 11.0
                    elif -6.0 <= dist_best_buy_pct < -3.5:
                        score += 8.0
                    elif dist_best_buy_pct > 4.5:
                        score -= 10.0

                    # Upside target potential headroom
                    score += min(18.0, max(0.0, est_upside_pct * 1.15))

                    # Healthy pullback RSI + accumulation volume + institutional delivery
                    if 42.0 <= rsi14 <= 64.0:
                        score += 10.0
                    elif rsi14 > 74.0:
                        score -= 8.0
                    if vol_ratio >= 1.25:
                        score += min(8.0, (vol_ratio - 1.0) * 6.0)
                    if deliv >= 45.0:
                        score += 8.0
                    elif deliv >= 35.0:
                        score += 4.0

                    ranked_out.append({
                        "symbol": sym,
                        "funnel_score": round(score, 2),
                        "rsi_14": round(rsi14, 1),
                        "vol_ratio": round(vol_ratio, 2),
                        "delivery_pct": deliv,
                        "avg_turnover_cr": meta["avg_turnover_cr"],
                        "exchange": meta["exchange"],
                        "dist_best_buy_pct": round(dist_best_buy_pct, 2),
                        "est_upside_pct": round(est_upside_pct, 2),
                    })
                else:
                    score = 40.0
                    if last_c > ema21:
                        score += 12.0
                    if last_c > ema50:
                        score += 12.0
                    if ema50 > ema200:
                        score += 12.0
                    if 46.0 <= rsi14 <= 68.0:
                        score += 10.0
                    elif rsi14 > 75.0:
                        score -= 6.0
                    if vol_ratio >= 1.35:
                        score += min(10.0, (vol_ratio - 1.0) * 8.0)
                    if 1.0 <= ret20 <= 22.0:
                        score += 6.0
                    if deliv >= 45.0:
                        score += 8.0
                    elif deliv >= 35.0:
                        score += 4.0

                    ranked_out.append({
                        "symbol": sym,
                        "funnel_score": round(score, 2),
                        "rsi_14": round(rsi14, 1),
                        "vol_ratio": round(vol_ratio, 2),
                        "delivery_pct": deliv,
                        "avg_turnover_cr": meta["avg_turnover_cr"],
                        "exchange": meta["exchange"],
                    })
            ranked_out.sort(key=lambda x: x["funnel_score"], reverse=True)
            return ranked_out

        ranked = await run_in_ml_executor(_score_universe_sync)
        shortlisted = ranked[:limit]
        candles_by_sym = {item["symbol"]: grouped[item["symbol"]][-250:] for item in shortlisted}
        if meta_out is not None:
            meta_out.update({
                "sector_universe_total": max(total_universe_count, len(stock_rows), len(seed_clean)),
                "passed_liquidity": len(stock_rows),
                "scored_count": len(ranked),
                "shortlisted_count": len(shortlisted),
                "source": "bhavcopy_local_db",
            })
        return shortlisted, candles_by_sym

    @staticmethod
    async def prefetch_local_daily_candles(
        symbols: List[str],
        *,
        min_bars: int = 120,
        max_stale_days: int = 5,
        limit_bars: int = 250,
    ) -> Dict[str, List[dict]]:
        """
        Batch-load local 1D OHLCV candles from PostgreSQL in one indexed query
        so sector scans (NIFTY_50, BANKING, etc.) avoid hammering Fyers 40 req/min quotas.
        Returns {} safely in unit tests or when local DB is unpopulated/stale.
        """
        if not symbols or os.getenv("PYTEST_CURRENT_TEST"):
            return {}
        try:
            from backend.core.database import AsyncSessionLocal
            from backend.models.candle import Candle

            clean_targets = list(dict.fromkeys(str(s).strip().upper() for s in symbols if s))
            if not clean_targets:
                return {}
            since_ts = datetime.now(timezone.utc) - timedelta(days=390)
            fresh_cutoff = datetime.now(timezone.utc) - timedelta(days=max_stale_days)

            async with AsyncSessionLocal() as db:
                rows = (
                    await db.execute(
                        select(
                            Candle.symbol,
                            Candle.timestamp,
                            Candle.open,
                            Candle.high,
                            Candle.low,
                            Candle.close,
                            Candle.volume,
                        )
                        .where(
                            Candle.timeframe == "1d",
                            Candle.timestamp >= since_ts,
                            Candle.symbol.in_(clean_targets),
                        )
                        .order_by(Candle.symbol, Candle.timestamp)
                    )
                ).all()

            grouped: Dict[str, List[dict]] = {}
            latest_ts_by_sym: Dict[str, datetime] = {}
            for sym, ts, o, h, l, c, v in rows:
                if ts is not None:
                    ts_aware = ts if getattr(ts, "tzinfo", None) else ts.replace(tzinfo=timezone.utc)
                    latest_ts_by_sym[sym] = ts_aware
                grouped.setdefault(sym, []).append({
                    "timestamp": ts.isoformat() if hasattr(ts, "isoformat") else str(ts),
                    "open": float(o),
                    "high": float(h),
                    "low": float(l),
                    "close": float(c),
                    "volume": int(v),
                })

            out: Dict[str, List[dict]] = {}
            for sym, bars in grouped.items():
                last_dt = latest_ts_by_sym.get(sym)
                if len(bars) >= min_bars and last_dt is not None and last_dt >= fresh_cutoff:
                    out[sym] = bars[-limit_bars:]
            return out
        except Exception as exc:
            logger.debug("Local daily candle prefetch skipped (%s)", exc)
            return {}

    @staticmethod
    async def run_high_profit_near_best_buy_funnel(
        limit: int = 50,
        min_price: float = 20.0,
        min_turnover_cr: float = 3.0,
        min_bars: int = 60,
    ) -> Tuple[List[dict], Dict[str, List[dict]]]:
        """Convenience wrapper for All-India Best-Entry & High-Profit Stage 1-2 Funnel."""
        return await BhavcopyService.run_local_vectorized_funnel(
            limit=limit,
            min_price=min_price,
            min_turnover_cr=min_turnover_cr,
            min_bars=min_bars,
            mode="HIGH_PROFIT_NEAR_BEST_BUY",
        )


def _ema_last(series: np.ndarray, span: int) -> float:
    if len(series) == 0:
        return 0.0
    alpha = 2.0 / (span + 1.0)
    ema = float(series[0])
    one_minus = 1.0 - alpha
    for val in series[1:]:
        ema = alpha * float(val) + one_minus * ema
    return ema


def _rsi14_last(closes: np.ndarray, period: int = 14) -> float:
    if len(closes) <= period:
        return 50.0
    deltas = np.diff(closes[-(period * 3 + 1) :])
    gains = np.where(deltas > 0, deltas, 0.0)
    losses = np.where(deltas < 0, -deltas, 0.0)
    avg_gain = float(np.mean(gains[:period]))
    avg_loss = float(np.mean(losses[:period]))
    for g, l in zip(gains[period:], losses[period:]):
        avg_gain = (avg_gain * (period - 1) + float(g)) / period
        avg_loss = (avg_loss * (period - 1) + float(l)) / period
    if avg_loss == 0.0:
        return 75.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


bhavcopy_service = BhavcopyService()
