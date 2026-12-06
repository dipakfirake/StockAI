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
from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from backend.core.database import AsyncSessionLocal
from backend.core.executors import run_in_ml_executor
from backend.core.logging_config import get_logger
from backend.data.ingestion.nse_scraper import nse_scraper
from backend.models.candle import Candle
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


def parse_nse_delivery_csv(csv_text: str) -> Dict[str, float]:
    """Parse NSE `sec_bhavdata_full_*.csv` returning symbol -> DELIV_PER percentage."""
    deliv_map: Dict[str, float] = {}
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
        if deliv_pct >= 0.0:
            # Prefer EQ series over secondary series if both exist
            if series == "EQ" or sym not in deliv_map:
                deliv_map[sym] = round(deliv_pct, 2)
    return deliv_map


def parse_nse_udiff_csv(
    csv_text: str,
    trade_date: date,
    deliv_map: Optional[Dict[str, float]] = None,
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
            delivery_pct=deliv_map.get(tckr),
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

        deliv_map: Dict[str, float] = {}
        if r_sec is not None:
            try:
                deliv_map = parse_nse_delivery_csv(r_sec.text)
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
    async def ingest_day(db: AsyncSession, trade_date: date, records: Optional[List[BhavcopyEquityRecord]] = None) -> dict:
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

            stock_payloads.append({
                "symbol": rec.symbol,
                "name": rec.name,
                "exchange": rec.exchange,
                "isin": rec.isin,
                "bse_scrip_code": rec.bse_scrip_code,
                "series": rec.series,
                "last_close": rec.close if is_newer_or_equal else (float(prev_close_db) if prev_close_db is not None else rec.close),
                "delivery_pct": rec.delivery_pct if is_newer_or_equal else prev_deliv,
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

        await db.commit()
        return {
            "trade_date": date_str,
            "stocks_upserted": len(stock_payloads),
            "candles_upserted": len(candle_payloads),
            "splits_adjusted": splits_adjusted,
        }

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
            synced = []
            for d in candidates:
                if not force_reingest and d in existing_dates:
                    continue
                res = await BhavcopyService.ingest_day(db, d)
                if res["candles_upserted"] > 0:
                    synced.append(res)
                if pace_seconds > 0:
                    await asyncio.sleep(pace_seconds)

            return {
                "checked_days": len(candidates),
                "days_ingested": len(synced),
                "details": synced,
            }

    @staticmethod
    async def run_local_vectorized_funnel(
        limit: int = 45,
        min_price: float = 20.0,
        min_turnover_cr: float = 2.0,
        min_bars: int = 60,
        mode: str = "LIQUID_MOMENTUM",
    ) -> Tuple[List[dict], Dict[str, List[dict]]]:
        """
        Stages 1 & 2 of the Full-Market NSE + BSE Funnel (ZERO external API calls):
        - Stage 1: Narrow SQL liquidity filter on `stocks` (`last_close >= min_price`, `avg_turnover_cr >= min_turnover_cr`).
        - Stage 2: Single batched query loading daily bars for filtered symbols, followed by
          vectorized NumPy scoring (`LIQUID_MOMENTUM` or `HIGH_PROFIT_NEAR_BEST_BUY`) to shortlist
          Top `limit` setups along with pre-hydrated candle slices for Stage 3.
        """
        async with AsyncSessionLocal() as db:
            stock_rows = (
                await db.execute(
                    select(
                        Stock.symbol,
                        Stock.name,
                        Stock.exchange,
                        Stock.delivery_pct,
                        Stock.avg_turnover_cr,
                        Stock.last_close,
                    ).where(
                        Stock.is_active.is_(True),
                        Stock.last_close >= min_price,
                        Stock.avg_turnover_cr >= min_turnover_cr,
                    )
                )
            ).all()

            if not stock_rows:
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
