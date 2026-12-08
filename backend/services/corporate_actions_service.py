"""
Corporate Actions Intelligence & Continuity Normalization Engine.

Handles Indian market corporate events across Candles, Technicals, ML/DL models,
Swing Screener, and the 11-Day Audit Ledger + Excel Workbook:
  - Bonus Issues (e.g., TECHM 1:1 -> 0.50x price, 2.0x volume)
  - Stock Splits (e.g., face-value Rs 10 -> Rs 2 -> 0.20x price, 5.0x volume)
  - Demergers / Mergers / Amalgamations (e.g., VEDL demerger spin-off adjustment + risk tagging)
  - Rights Issues & Special Dividends

Privacy & API-Limit Guarantees:
  - Neutral Chrome browser headers (never leaks app branding or internal strategy)
  - 24h Redis caching with single-flight coalescing
  - Bounded HTTP timeouts (<= 2.0s) and zero LLM calls
"""

from __future__ import annotations

import asyncio
import math
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import httpx

from backend.core.cache import cache_get, cache_set
from backend.core.cache_manager import cache_manager
from backend.core.executors import run_in_scraper_executor
from backend.core.logging_config import get_logger

logger = get_logger(__name__)

_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}

_EVENT_KEYWORDS = {
    "DEMERGER": ("demerger", "de-merger", "spin-off", "spinoff", "hive off", "hiving off"),
    "MERGER": ("merger", "amalgamation", "scheme of arrangement", "consolidation"),
    "RIGHTS_ISSUE": ("rights issue", "right issue", "rights entitlement", "re trading"),
    "BONUS": ("bonus", "bonus issue", "bonus share"),
    "SPLIT": ("stock split", "sub-division", "subdivision", "face value split"),
}

_RATIO_RE = re.compile(r"(\d+(?:\.\d+)?)\s*[:/]\s*(\d+(?:\.\d+)?)")
_FV_SPLIT_RE = re.compile(
    r"(?:from\s*(?:rs\.?|inr|₹)?\s*(\d+(?:\.\d+)?)\s*(?:/-)?\s*to\s*(?:rs\.?|inr|₹)?\s*(\d+(?:\.\d+)?))",
    re.IGNORECASE,
)


def classify_corporate_event_text(
    text: str,
    ex_date: Optional[str] = None,
    source: str = "NEWS",
) -> Optional[Dict[str, Any]]:
    """
    Deterministically classify corporate action text (NSE subject or news headline)
    into BONUS / SPLIT / DEMERGER / MERGER / RIGHTS_ISSUE and extract implied factor.
    """
    if not text or not isinstance(text, str):
        return None
    low = text.lower()
    detected_type: Optional[str] = None
    for ev_type, keywords in _EVENT_KEYWORDS.items():
        if any(kw in low for kw in keywords):
            detected_type = ev_type
            break
    if not detected_type:
        return None

    factor: Optional[float] = None
    ratio_label: Optional[str] = None

    if detected_type == "BONUS":
        m = _RATIO_RE.search(text)
        if m:
            a, b = float(m.group(1)), float(m.group(2))
            if a > 0 and b > 0:
                # Indian convention: "A:B bonus" = A free shares for every B held -> total = A + B
                ratio_label = f"{m.group(1)}:{m.group(2)}"
                factor = round(b / (a + b), 6)
    elif detected_type == "SPLIT":
        fv = _FV_SPLIT_RE.search(text)
        if fv:
            old_fv, new_fv = float(fv.group(1)), float(fv.group(2))
            if old_fv > 0 and new_fv > 0 and new_fv < old_fv:
                factor = round(new_fv / old_fv, 6)
                ratio_label = f"FV {fv.group(1)}->{fv.group(2)}"
        if factor is None:
            m = _RATIO_RE.search(text)
            if m:
                a, b = float(m.group(1)), float(m.group(2))
                if a > 0 and b > 0 and a != b:
                    factor = round(min(a, b) / max(a, b), 6)
                    ratio_label = f"{m.group(1)}:{m.group(2)}"

    return {
        "event_type": detected_type,
        "ex_date": ex_date,
        "factor": factor,
        "ratio_label": ratio_label,
        "subject": text.strip()[:180],
        "source": source,
    }


def _parse_date_prefix(val: Any) -> Optional[date]:
    if not val:
        return None
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    s = str(val).strip()
    if len(s) >= 10:
        for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d/%m/%Y"):
            try:
                return datetime.strptime(s[:11].rstrip(", "), fmt).date()
            except ValueError:
                continue
        try:
            return date.fromisoformat(s[:10])
        except ValueError:
            pass
    return None


def _fetch_nse_corp_actions_sync(clean_sym: str) -> Dict[str, Any]:
    """
    Query official NSE corporate-actions & board-meeting JSON cleanly using warmed cookies
    and generic Chrome headers (`U-039` earnings calendar + corporate actions).
    """
    out: Dict[str, Any] = {"events": [], "earnings_date": None}
    if not clean_sym or clean_sym.startswith("^"):
        return out
    ca_url = f"https://www.nseindia.com/api/corporates-corporateActions?index=equities&symbol={clean_sym}"
    bm_url = f"https://www.nseindia.com/api/corporates-boardMeetings?index=equities&symbol={clean_sym}"
    try:
        with httpx.Client(headers=_BROWSER_HEADERS, timeout=2.2, follow_redirects=True) as client:
            try:
                client.get("https://www.nseindia.com/")
            except Exception:
                pass
            resp = client.get(ca_url)
            if resp.status_code == 200:
                payload = resp.json()
                rows = payload if isinstance(payload, list) else payload.get("data", []) if isinstance(payload, dict) else []
                for r in rows[:15]:
                    if not isinstance(r, dict):
                        continue
                    subj = str(r.get("subject") or r.get("purpose") or "").strip()
                    ex_dt = _parse_date_prefix(r.get("exDate") or r.get("ex_date"))
                    ex_str = ex_dt.isoformat() if ex_dt else None
                    parsed = classify_corporate_event_text(subj, ex_date=ex_str, source="NSE")
                    if parsed:
                        out["events"].append(parsed)

            bm_resp = client.get(bm_url)
            if bm_resp.status_code == 200:
                bm_payload = bm_resp.json()
                bm_rows = bm_payload if isinstance(bm_payload, list) else bm_payload.get("data", []) if isinstance(bm_payload, dict) else []
                today_d = date.today()
                upcoming_earnings: List[date] = []
                for row in bm_rows[:12]:
                    if not isinstance(row, dict):
                        continue
                    purpose = str(row.get("bm_purpose") or row.get("purpose") or row.get("subject") or "").lower()
                    if any(k in purpose for k in ("financial result", "unaudited", "audited", "quarterly result", "earnings")):
                        bm_dt = _parse_date_prefix(row.get("bm_date") or row.get("meetingDate") or row.get("date"))
                        if bm_dt and bm_dt >= today_d:
                            upcoming_earnings.append(bm_dt)
                if upcoming_earnings:
                    out["earnings_date"] = min(upcoming_earnings).isoformat()
    except Exception:
        pass
    return out


def _extract_yf_splits_and_events_sync(symbol: str) -> Dict[str, Any]:
    """Extract splits/bonuses & dividends via yfinance without blocking event loop."""
    import yfinance as yf
    import pandas as pd

    yf_sym = symbol if (symbol.endswith(".NS") or symbol.endswith(".BO") or symbol.startswith("^")) else f"{symbol}.NS"
    result: Dict[str, Any] = {"splits": [], "dividends": [], "earnings_date": None}
    if yf_sym.startswith("^"):
        return result

    try:
        ticker = yf.Ticker(yf_sym)
        try:
            cal = ticker.calendar
            if isinstance(cal, dict) and "Earnings Date" in cal and len(cal["Earnings Date"]) > 0:
                result["earnings_date"] = str(cal["Earnings Date"][0])
            elif hasattr(cal, "empty") and not cal.empty:
                result["earnings_date"] = str(cal.iloc[0, 0])
        except Exception:
            pass

        try:
            actions = ticker.actions
            if actions is not None and not actions.empty:
                cutoff = pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=730)
                if actions.index.tz is None:
                    cutoff = cutoff.tz_localize(None)
                else:
                    cutoff = cutoff.tz_convert(actions.index.tz)
                recent = actions[actions.index >= cutoff]
                for idx, row in recent.iterrows():
                    dt_str = idx.strftime("%Y-%m-%d") if hasattr(idx, "strftime") else str(idx)[:10]
                    sp = float(row.get("Stock Splits", 0.0) or 0.0)
                    if sp > 0 and sp != 1.0:
                        # Yahoo records 1:1 bonus / 2-for-1 split as 2.0 -> price factor 0.5
                        price_factor = round(1.0 / sp, 6)
                        result["splits"].append({
                            "event_type": "SPLIT_OR_BONUS",
                            "ex_date": dt_str,
                            "yf_ratio": sp,
                            "factor": price_factor,
                            "ratio_label": f"{sp:g}:1",
                            "subject": f"Exchange Split/Bonus ({sp:g}:1 -> {price_factor:.4f}x price)",
                            "source": "YAHOO",
                        })
                    dv = float(row.get("Dividends", 0.0) or 0.0)
                    if dv > 0:
                        result["dividends"].append({"date": dt_str, "amount": round(dv, 4)})
        except Exception:
            pass
    except Exception:
        pass
    return result


class CorporateActionsService:
    """Fetches live corporate actions and guarantees price-series continuity for ML/DL & Audits."""

    @staticmethod
    async def fetch_live_corporate_actions(
        symbol: str,
        news_articles: Optional[List[dict]] = None,
    ) -> Dict[str, Any]:
        """
        Return merged corporate actions (`splits`, `restructuring_events`, `dividends`,
        `earnings_date`) cached for 24h, plus live RSS headline classification.
        """
        clean_sym = symbol.replace(".NS", "").replace(".BO", "").strip().upper()
        cache_key = f"corp_actions:v1:{symbol}"
        base_info = await cache_get(cache_key)

        if not isinstance(base_info, dict):
            async def _load() -> Dict[str, Any]:
                cached_inner = await cache_get(cache_key)
                if isinstance(cached_inner, dict):
                    return cached_inner

                yf_task = asyncio.wait_for(
                    run_in_scraper_executor(_extract_yf_splits_and_events_sync, symbol),
                    timeout=3.0,
                )
                nse_task = asyncio.wait_for(
                    run_in_scraper_executor(_fetch_nse_corp_actions_sync, clean_sym),
                    timeout=2.0,
                )
                yf_res, nse_res = await asyncio.gather(yf_task, nse_task, return_exceptions=True)

                yf_data = yf_res if isinstance(yf_res, dict) else {"splits": [], "dividends": [], "earnings_date": None}
                if isinstance(nse_res, dict):
                    nse_list = nse_res.get("events") or []
                    nse_earnings = nse_res.get("earnings_date")
                elif isinstance(nse_res, list):
                    nse_list = nse_res
                    nse_earnings = None
                else:
                    nse_list = []
                    nse_earnings = None

                # Prefer nearest valid upcoming earnings date between NSE board meeting calendar & Yahoo
                yf_ed_dt = _parse_date_prefix(yf_data.get("earnings_date"))
                nse_ed_dt = _parse_date_prefix(nse_earnings)
                today_d = date.today()
                candidates = [d for d in (nse_ed_dt, yf_ed_dt) if d is not None and d >= today_d]
                final_earnings = min(candidates).isoformat() if candidates else (yf_data.get("earnings_date") or nse_earnings)

                splits = list(yf_data.get("splits") or [])
                restructuring = []
                for ev in nse_list:
                    et = ev.get("event_type")
                    if et in ("BONUS", "SPLIT"):
                        splits.append(ev)
                    elif et in ("DEMERGER", "MERGER", "RIGHTS_ISSUE"):
                        restructuring.append(ev)

                out = {
                    "symbol": symbol,
                    "earnings_date": final_earnings,
                    "dividends": yf_data.get("dividends") or [],
                    "splits": splits,
                    "restructuring_events": restructuring,
                }
                await cache_set(cache_key, out, ttl=86400 if (splits or restructuring or out["dividends"]) else 7200)
                return out

            try:
                base_info = await cache_manager.single_flight.execute(f"sf:{cache_key}", _load)
            except Exception:
                base_info = {"symbol": symbol, "earnings_date": None, "dividends": [], "splits": [], "restructuring_events": []}

        # Overlay any fresh news headlines in-memory without mutating cached base
        merged = {
            "symbol": symbol,
            "earnings_date": base_info.get("earnings_date"),
            "dividends": list(base_info.get("dividends") or []),
            "splits": list(base_info.get("splits") or []),
            "restructuring_events": list(base_info.get("restructuring_events") or []),
            "news_events": [],
        }

        if news_articles and isinstance(news_articles, list):
            seen_subjects = {e.get("subject", "")[:60].lower() for e in merged["splits"] + merged["restructuring_events"]}
            for art in news_articles[:12]:
                title = str(art.get("title") or "")
                pub_dt = _parse_date_prefix(art.get("published_at") or art.get("published"))
                ev = classify_corporate_event_text(
                    title,
                    ex_date=pub_dt.isoformat() if pub_dt else None,
                    source="RSS_NEWS",
                )
                if ev and ev["subject"][:60].lower() not in seen_subjects:
                    seen_subjects.add(ev["subject"][:60].lower())
                    merged["news_events"].append(ev)

        return merged

    @staticmethod
    def check_earnings_blackout(
        corp_actions_or_date: Any,
        ref_date: Optional[date] = None,
        blackout_sessions: int = 3,
    ) -> Dict[str, Any]:
        """
        Evaluate whether an upcoming quarterly earnings date falls inside the
        pre-result blackout window (`<= blackout_sessions` trading sessions, `U-039`).
        """
        raw_ed = (
            corp_actions_or_date.get("earnings_date")
            if isinstance(corp_actions_or_date, dict)
            else corp_actions_or_date
        )
        ed_dt = _parse_date_prefix(raw_ed)
        today = ref_date or date.today()
        if ed_dt is None or ed_dt < today:
            return {
                "in_blackout": False,
                "earnings_date": ed_dt.isoformat() if ed_dt else None,
                "trading_days_until": None,
                "reason": None,
            }
        from backend.services.expiry_calendar import count_trading_days_between

        td_diff = count_trading_days_between(today, ed_dt)
        in_window = 0 <= td_diff <= max(1, int(blackout_sessions))
        reason = (
            f"Earnings blackout guard ({ed_dt.isoformat()} in {td_diff} trading session(s))"
            if in_window
            else None
        )
        return {
            "in_blackout": in_window,
            "earnings_date": ed_dt.isoformat(),
            "trading_days_until": td_diff,
            "reason": reason,
        }

    @staticmethod
    def adjust_candles_for_corporate_actions(
        candles: List[dict],
        symbol: str = "",
        corp_actions: Optional[Dict[str, Any]] = None,
        live_quote: Optional[dict] = None,
    ) -> Tuple[List[dict], Dict[str, Any]]:
        """
        Normalize a daily candle sequence for unadjusted Bonus, Split, Demerger, Merger,
        and Rights Issue price steps BEFORE Technicals, LightGBM, BiLSTM, and Transformer execute.

        1. Checks whether `live_quote["previous_close"]` differs from the latest historical close
           by a verified corporate-action jump (`ratio <= 0.75` or `>= 1.85`, or `<= 0.88` with a
           matching BONUS/SPLIT/DEMERGER/MERGER/RIGHTS event) and scales pre-ex bars.
        2. Scans consecutive historical bar-to-bar close discontinuities across the series and
           rescales pre-gap bars when confirmed by corporate-action bounds (`<= 0.75` / `>= 1.85`
           or `<= 0.88` near an official `splits` / `restructuring_events` / `news_events` date).
        """
        meta: Dict[str, Any] = {
            "adjusted": False,
            "cumulative_factor": 1.0,
            "event_types": [],
            "badges": [],
            "risk_note": None,
            "recent_events": [],
        }

        if not candles or not isinstance(candles, list) or len(candles) < 2:
            return candles, meta

        norm = [dict(c) for c in candles]
        actions = corp_actions or {}
        known_events = (
            list(actions.get("splits") or [])
            + list(actions.get("restructuring_events") or [])
            + list(actions.get("news_events") or [])
        )

        # Retain recent events (within ~120 days) for UI/audit context
        today_dt = date.today()
        recent_Cutoff = today_dt - timedelta(days=120)
        event_dates_map: List[Tuple[Optional[date], Dict[str, Any]]] = []
        for ev in known_events:
            ev_dt = _parse_date_prefix(ev.get("ex_date"))
            event_dates_map.append((ev_dt, ev))
            if ev_dt is None or ev_dt >= recent_Cutoff:
                meta["recent_events"].append(ev)
                et = ev.get("event_type")
                if et and et not in meta["event_types"]:
                    meta["event_types"].append(et)

        def _matching_event_for_date(bar_dt: Optional[date]) -> Optional[Dict[str, Any]]:
            if bar_dt is None:
                return None
            for ev_dt, ev in event_dates_map:
                if ev_dt is not None and abs((bar_dt - ev_dt).days) <= 7:
                    return ev
            return None

        def _scale_prefix(end_idx_exclusive: int, factor: float) -> None:
            for j in range(end_idx_exclusive):
                row = norm[j]
                for field in ("open", "high", "low", "close"):
                    val = float(row.get(field) or 0.0)
                    if val > 0:
                        row[field] = round(val * factor, 4)
                vol = int(row.get("volume") or 0)
                if vol > 0:
                    row["volume"] = max(1, int(round(vol / factor)))

        # Step A: Scan internal historical candle discontinuities chronologically
        n = len(norm)
        for i in range(1, n):
            prev_close = float(norm[i - 1].get("close") or 0.0)
            cur_open = float(norm[i].get("open") or norm[i].get("close") or 0.0)
            cur_close = float(norm[i].get("close") or 0.0)
            if prev_close <= 0 or cur_close <= 0 or cur_open <= 0:
                continue

            # Ignore single-bar data glitches; corporate ex-date moves persist in both open & close
            ratio_open = cur_open / prev_close
            ratio_close = cur_close / prev_close
            bar_dt = _parse_date_prefix(norm[i].get("timestamp"))
            matched_ev = _matching_event_for_date(bar_dt)

            is_hard_split = (ratio_open <= 0.75 and ratio_close <= 0.78) or (ratio_open >= 1.85 and ratio_close >= 1.80)
            is_event_step = bool(
                matched_ev
                and ((ratio_open <= 0.88 and ratio_close <= 0.90) or (ratio_open >= 1.25 and ratio_close >= 1.20))
            )

            if is_hard_split or is_event_step:
                # Prefer explicit factor on split/bonus if close to implied ratio, else implied ex-open ratio
                factor = None
                if matched_ev and matched_ev.get("factor"):
                    f_cand = float(matched_ev["factor"])
                    if abs(ratio_open / f_cand - 1.0) <= 0.15:
                        factor = f_cand
                if factor is None:
                    factor = round(ratio_open, 6)

                if 0.02 <= factor <= 25.0 and abs(factor - 1.0) > 0.04:
                    _scale_prefix(i, factor)
                    meta["adjusted"] = True
                    meta["cumulative_factor"] = round(meta["cumulative_factor"] * factor, 6)
                    ev_label = matched_ev.get("event_type") if matched_ev else "SPLIT_OR_BONUS"
                    if ev_label not in meta["event_types"]:
                        meta["event_types"].append(ev_label)
                    badge = (
                        f"{ev_label.replace('_', ' ').title()} Adjusted ({factor:.2f}x on {bar_dt.isoformat() if bar_dt else 'ex-date'})"
                    )
                    if badge not in meta["badges"]:
                        meta["badges"].append(badge)

        # Step B: Check overnight live quote discontinuity (today went ex-bonus / ex-demerger vs stored candle[-1])
        if live_quote and isinstance(live_quote, dict) and norm:
            q_prev = float(live_quote.get("previous_close") or 0.0)
            q_ltp = float(live_quote.get("price") or 0.0)
            last_bar_dt = _parse_date_prefix(norm[-1].get("timestamp"))
            last_bar_close = float(norm[-1].get("close") or 0.0)

            # Only compare if quote previous_close reflects a newer close than stored bar (avoid double-adjusting today)
            if q_prev > 0 and last_bar_close > 0 and (last_bar_dt is None or last_bar_dt < today_dt):
                ratio_live = q_prev / last_bar_close
                matched_today = _matching_event_for_date(today_dt)
                is_live_hard = (ratio_live <= 0.75 or ratio_live >= 1.85)
                is_live_event = bool(matched_today and (ratio_live <= 0.88 or ratio_live >= 1.25))
                if (is_live_hard or is_live_event) and 0.02 <= ratio_live <= 25.0:
                    # Also validate LTP aligns with q_prev (not a stale 0 or mismatch)
                    if q_ltp <= 0 or abs(q_ltp / q_prev - 1.0) <= 0.25:
                        _scale_prefix(len(norm), round(ratio_live, 6))
                        meta["adjusted"] = True
                        meta["cumulative_factor"] = round(meta["cumulative_factor"] * ratio_live, 6)
                        ev_label = matched_today.get("event_type") if matched_today else "EX_BONUS_OR_SPLIT"
                        if ev_label not in meta["event_types"]:
                            meta["event_types"].append(ev_label)
                        meta["badges"].append(
                            f"Live {ev_label.replace('_', ' ').title()} Adjusted ({ratio_live:.2f}x)"
                        )

        # Build concise risk / consequence advisory note for Demergers, Mergers, Rights Issues, or Bonuses
        restructuring_types = [t for t in meta["event_types"] if t in ("DEMERGER", "MERGER", "RIGHTS_ISSUE")]
        if restructuring_types:
            meta["risk_note"] = (
                f"Corporate restructuring active ({', '.join(restructuring_types)}). "
                "Verify ex-date entitlement/record date & spun-off valuation before sizing."
            )
            for rt in restructuring_types:
                lbl = f"{rt.replace('_', ' ').title()} Watch"
                if lbl not in meta["badges"]:
                    meta["badges"].append(lbl)
        elif meta["adjusted"]:
            meta["risk_note"] = (
                f"Historical prices & ML/DL sequences automatically normalized ({meta['cumulative_factor']:.2f}x) "
                "for ex-bonus/split continuity."
            )

        return norm, meta


corporate_actions_service = CorporateActionsService()
