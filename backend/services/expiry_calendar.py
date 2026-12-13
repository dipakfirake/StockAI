"""
Multi-Exchange NSE/BSE Expiry Calendar, Holiday Registry & Unified F&O Lot Master (`U-040`, `U-048`, `U-142`, `U-143`).

Single source of truth for:
  - NSE/BSE trading holidays (`2025-2027` expandable + dynamic override)
  - Weekly & monthly F&O expiry schedules across NIFTY, BANKNIFTY, FINNIFTY, MIDCPNIFTY, SENSEX, and stocks
    with automatic backward holiday shifting to the prior valid trading day
  - Rolling dynamic RBI MPC, Union Budget, CPI/IIP, and MSCI/FTSE rebalance calendar
  - Unified Lot Size & Strike Step Size registry synced dynamically with NSE FO Bhavcopy
"""

from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta
from threading import RLock
from typing import Any, Dict, List, Optional, Tuple

# Expanded trading holiday registry (ISO dates YYYY-MM-DD)
NSE_HOLIDAYS: set[str] = {
    # 2025 core holidays
    "2025-02-26", "2025-03-14", "2025-03-31", "2025-04-10", "2025-04-14",
    "2025-04-18", "2025-05-01", "2025-08-15", "2025-08-27", "2025-10-02",
    "2025-10-21", "2025-10-22", "2025-11-05", "2025-12-25",
    # 2026 core holidays (synced with nse_scraper.NSE_HOLIDAYS_2026)
    "2026-01-26", "2026-03-02", "2026-03-30", "2026-04-14", "2026-05-01",
    "2026-08-15", "2026-10-02", "2026-10-20", "2026-11-10", "2026-11-24",
    "2026-12-25",
    # 2027 core fixed/tentative holidays
    "2027-01-26", "2027-03-22", "2027-03-26", "2027-04-14", "2027-05-01",
    "2027-08-15", "2027-10-02", "2027-10-29", "2027-11-15", "2027-12-25",
}

_CALENDAR_LOCK = RLock()

# Canonical F&O Lot Sizes (single source of truth shared between Options & Futures engines)
DEFAULT_FNO_LOT_SIZES: Dict[str, int] = {
    "^NSEI": 75,
    "NIFTY": 75,
    "^NSEBANK": 30,
    "BANKNIFTY": 30,
    "^CNXFIN": 65,
    "FINNIFTY": 65,
    "^NSEMDCP50": 120,
    "MIDCPNIFTY": 120,
    "^BSESN": 20,
    "SENSEX": 20,
    "^CNXIT": 25,
    "NIFTYIT": 25,
    "^CNXAUTO": 50,
    "RELIANCE": 500,
    "TCS": 175,
    "HDFCBANK": 550,
    "ICICIBANK": 700,
    "INFY": 400,
    "SBIN": 750,
    "BHARTIARTL": 475,
    "ITC": 1600,
    "KOTAKBANK": 400,
    "LT": 150,
    "AXISBANK": 625,
    "TATAMOTORS": 550,
    "TMPV": 700,
    "TMCV": 700,
    "BAJFINANCE": 125,
    "MARUTI": 50,
    "SUNPHARMA": 350,
    "HCLTECH": 350,
    "WIPRO": 1500,
    "ASIANPAINT": 200,
    "TITAN": 175,
    "ADANIENT": 300,
    "NTPC": 1500,
    "POWERGRID": 1800,
    "M&M": 350,
    "ULTRACEMCO": 50,
    "TATASTEEL": 5500,
    "HINDALCO": 1400,
}

_RUNTIME_LOT_SIZES: Dict[str, int] = dict(DEFAULT_FNO_LOT_SIZES)

# Canonical Index Weekly/Monthly Expiry Weekday Rules (Python weekday: Mon=0 .. Sun=6)
# Note: SEBI standardized single weekly benchmark per exchange -> NIFTY on Thursday/Tue per exchange schedule;
# here NIFTY weekly=Thursday (3), SENSEX weekly=Tuesday (1); BANKNIFTY/FINNIFTY/MIDCPNIFTY/Stock=monthly last Thursday (3).
_INDEX_EXPIRY_RULES: Dict[str, Dict[str, Any]] = {
    "NIFTY": {"exchange": "NSE", "weekly_weekday": 3, "monthly_weekday": 3, "has_weekly": True, "step": 50},
    "SENSEX": {"exchange": "BSE", "weekly_weekday": 1, "monthly_weekday": 1, "has_weekly": True, "step": 100},
    "BANKNIFTY": {"exchange": "NSE", "weekly_weekday": None, "monthly_weekday": 3, "has_weekly": False, "step": 100},
    "FINNIFTY": {"exchange": "NSE", "weekly_weekday": None, "monthly_weekday": 3, "has_weekly": False, "step": 50},
    "MIDCPNIFTY": {"exchange": "NSE", "weekly_weekday": None, "monthly_weekday": 3, "has_weekly": False, "step": 25},
    "NIFTYIT": {"exchange": "NSE", "weekly_weekday": None, "monthly_weekday": 3, "has_weekly": False, "step": 100},
}


def update_holidays(extra_dates: List[str]) -> None:
    """Thread-safely merge dynamically fetched exchange holiday dates into registry."""
    with _CALENDAR_LOCK:
        for ds in extra_dates:
            if isinstance(ds, str) and len(ds) >= 10:
                NSE_HOLIDAYS.add(ds[:10])


def is_trading_day(d: Optional[date] = None) -> bool:
    """Return True if date is a weekday and not in NSE_HOLIDAYS."""
    d = d or date.today()
    if d.weekday() >= 5:
        return False
    return d.isoformat() not in NSE_HOLIDAYS


def prev_trading_day(d: date) -> date:
    """Return the most recent valid trading day <= `d`."""
    cur = d
    for _ in range(15):
        if is_trading_day(cur):
            return cur
        cur -= timedelta(days=1)
    return cur


def next_trading_day(d: date) -> date:
    """Return the nearest valid trading day >= `d`."""
    cur = d
    for _ in range(15):
        if is_trading_day(cur):
            return cur
        cur += timedelta(days=1)
    return cur


def add_trading_days(start: date, trading_days: int) -> date:
    """Move forward or backward N trading days skipping weekends & holidays."""
    step = 1 if trading_days >= 0 else -1
    rem = abs(trading_days)
    cur = start
    guard = 0
    while rem > 0 and guard < 400:
        cur += timedelta(days=step)
        guard += 1
        if is_trading_day(cur):
            rem -= 1
    return cur


def count_trading_days_between(start: date, end: date) -> int:
    """Count trading sessions strictly after `start` up to `end` (or negative if reversed)."""
    if start == end:
        return 0
    sign = 1 if end > start else -1
    lo, hi = (start, end) if end > start else (end, start)
    cnt = 0
    cur = lo + timedelta(days=1)
    while cur <= hi:
        if is_trading_day(cur):
            cnt += 1
        cur += timedelta(days=1)
    return cnt * sign


def is_fno_contract_token(symbol: str) -> bool:
    """
    Detect derivatives contract tickers cleanly (e.g. `NIFTY26DECFUT`, `NSE:BANKNIFTY26DEC52000CE`,
    `NIFTY26D1024500PE`, `RELIANCE26DEC1300CE`) without falsely matching equities like `RELIANCE`.
    """
    import re
    s = (symbol or "").strip().upper()
    if not s:
        return False
    core = s.split(":", 1)[-1].replace(".NS", "").replace(".BO", "").strip()
    if core.endswith("-FUT") or re.search(r"\d{2}(?:[A-Z]{3}|\d{2})FUT$", core):
        return True
    if re.search(r"\d{2}(?:[A-Z]{3}|[1-9OND]\d{2})\d+(?:\.\d+)?(?:CE|PE)$", core):
        return True
    if re.search(r"\d{4,}(?:\.\d+)?(?:CE|PE)$", core):
        return True
    return False


def normalize_fno_key(symbol: str) -> str:
    """Normalize index/stock tickers into canonical uppercase F&O underlying lookup key."""
    s = (symbol or "").strip().upper()
    s = s.replace("NSE:", "").replace("BSE:", "").replace("-INDEX", "").replace("-EQ", "").replace("-FUT", "")
    alias = {
        "^NSEI": "NIFTY",
        "NIFTY50": "NIFTY",
        "NIFTY 50": "NIFTY",
        "NIFTY.NS": "NIFTY",
        "^NSEBANK": "BANKNIFTY",
        "NIFTYBANK": "BANKNIFTY",
        "BANKNIFTY.NS": "BANKNIFTY",
        "^CNXFIN": "FINNIFTY",
        "FINNIFTY.NS": "FINNIFTY",
        "NIFTYFIN": "FINNIFTY",
        "^NSEMDCP50": "MIDCPNIFTY",
        "CNXMIDCAP": "MIDCPNIFTY",
        "NIFTYMIDCAP50": "MIDCPNIFTY",
        "MIDCPNIFTY.NS": "MIDCPNIFTY",
        "^BSESN": "SENSEX",
        "SENSEX.BO": "SENSEX",
        "^CNXIT": "NIFTYIT",
        "NIFTYIT.NS": "NIFTYIT",
        "^CNXAUTO": "CNXAUTO",
        "NIFTYAUTO": "CNXAUTO",
    }
    if s in alias:
        return alias[s]
    return s.replace(".NS", "").replace(".BO", "").replace("^", "")


def update_dynamic_lot_sizes(mapping: Dict[str, int]) -> int:
    """Thread-safely update runtime F&O lot sizes parsed from exchange FO Bhavcopy / Master."""
    updated = 0
    with _CALENDAR_LOCK:
        for raw_sym, lot in mapping.items():
            try:
                lot_int = int(lot)
            except (TypeError, ValueError):
                continue
            if lot_int <= 0 or lot_int > 100_000:
                continue
            norm = normalize_fno_key(raw_sym)
            _RUNTIME_LOT_SIZES[raw_sym.upper()] = lot_int
            _RUNTIME_LOT_SIZES[norm] = lot_int
            updated += 1
    return updated


def get_lot_size(symbol: str, *, spot_price: float = 0.0) -> int:
    """Unified F&O lot size lookup shared across Options & Futures engines (`U-143`)."""
    raw = (symbol or "").upper().strip()
    norm = normalize_fno_key(raw)
    with _CALENDAR_LOCK:
        if raw in _RUNTIME_LOT_SIZES:
            return _RUNTIME_LOT_SIZES[raw]
        if norm in _RUNTIME_LOT_SIZES:
            return _RUNTIME_LOT_SIZES[norm]
        # Match prefixed keys like "^NSEI" / "RELIANCE.NS"
        clean_base = raw.replace(".NS", "").replace(".BO", "")
        if clean_base in _RUNTIME_LOT_SIZES:
            return _RUNTIME_LOT_SIZES[clean_base]
    if spot_price > 0:
        return max(100, int(round(500_000.0 / max(spot_price, 50.0) / 25.0)) * 25)
    return 100


def get_step_size(symbol: str, spot_price: float = 0.0) -> int:
    """Unified strike interval step size across all NSE/BSE index and stock options."""
    norm = normalize_fno_key(symbol)
    if norm in _INDEX_EXPIRY_RULES:
        return int(_INDEX_EXPIRY_RULES[norm]["step"])
    if spot_price <= 0:
        return 50
    if spot_price < 500:
        return 5
    if spot_price < 2000:
        return 10
    if spot_price < 5000:
        return 20
    return 50


def _last_weekday_of_month(year: int, month: int, weekday: int) -> date:
    last_day = calendar.monthrange(year, month)[1]
    dt = date(year, month, last_day)
    offset = (dt.weekday() - weekday) % 7
    return dt - timedelta(days=offset)


def _monthly_expiry_for(year: int, month: int, weekday: int) -> Tuple[date, bool]:
    raw = _last_weekday_of_month(year, month, weekday)
    shifted = prev_trading_day(raw)
    return shifted, (shifted != raw)


def _next_weekly_expiry(ref_date: date, target_weekday: int) -> Tuple[date, bool]:
    days_ahead = (target_weekday - ref_date.weekday()) % 7
    # If today is expiry day itself and market closed or upcoming, allow today (>=0)
    raw = ref_date + timedelta(days=days_ahead)
    shifted = prev_trading_day(raw)
    if shifted < ref_date:
        raw_next = raw + timedelta(days=7)
        shifted = prev_trading_day(raw_next)
        return shifted, (shifted != raw_next)
    return shifted, (shifted != raw)


def compute_expiry_schedule(symbol: str = "NIFTY", ref_date: Optional[date] = None) -> Dict[str, Any]:
    """
    Compute exact exchange-holiday-adjusted weekly, near-monthly, and next-monthly
    F&O expiries + DTE for any equity or index (`U-142`).
    """
    today = ref_date or date.today()
    norm = normalize_fno_key(symbol)
    rule = _INDEX_EXPIRY_RULES.get(norm, {
        "exchange": "NSE",
        "weekly_weekday": None,
        "monthly_weekday": 3,
        "has_weekly": False,
    })

    monthly_wd = int(rule["monthly_weekday"])
    m_exp, m_shifted = _monthly_expiry_for(today.year, today.month, monthly_wd)
    cur_y, cur_m = today.year, today.month
    if m_exp < today:
        cur_m += 1
        if cur_m > 12:
            cur_m = 1
            cur_y += 1
        m_exp, m_shifted = _monthly_expiry_for(cur_y, cur_m, monthly_wd)

    nxt_m = cur_m + 1
    nxt_y = cur_y + (1 if nxt_m > 12 else 0)
    if nxt_m > 12:
        nxt_m = 1
    next_m_exp, _ = _monthly_expiry_for(nxt_y, nxt_m, monthly_wd)

    has_weekly = bool(rule.get("has_weekly")) and rule.get("weekly_weekday") is not None
    w_exp: Optional[date] = None
    w_shifted = False
    if has_weekly:
        w_exp, w_shifted = _next_weekly_expiry(today, int(rule["weekly_weekday"]))

    active_exp = w_exp if (has_weekly and w_exp is not None) else m_exp
    dte_active = max(1, (active_exp - today).days)
    dte_monthly = max(1, (m_exp - today).days)
    dte_weekly = max(1, (w_exp - today).days) if w_exp is not None else None

    return {
        "underlying": norm,
        "exchange": rule["exchange"],
        "has_weekly": has_weekly,
        "active_expiry": active_exp.isoformat(),
        "next_weekly_expiry": w_exp.isoformat() if w_exp else None,
        "next_monthly_expiry": m_exp.isoformat(),
        "following_monthly_expiry": next_m_exp.isoformat(),
        "dte_active": dte_active,
        "dte_weekly": dte_weekly,
        "dte_monthly": dte_monthly,
        "is_expiry_day": active_exp == today,
        "is_expiry_week": dte_monthly <= 5,
        "holiday_shifted": bool(w_shifted if has_weekly else m_shifted),
    }


def get_macro_calendar_events(ref_date: Optional[date] = None) -> List[Dict[str, Any]]:
    """
    Generate year-agnostic dynamic Indian market macro, expiry, holiday, CPI/Budget,
    and MSCI/FTSE semi-annual passive rebalance calendar events (`U-040`, `U-048`).
    """
    today = ref_date or date.today()
    events: List[Dict[str, Any]] = []

    if today.isoformat() in NSE_HOLIDAYS:
        events.append({
            "name": "Exchange Trading Holiday",
            "event_date": today.isoformat(),
            "type": "HOLIDAY",
            "impact": "HIGH",
            "description": "NSE & BSE cash and F&O segments closed today.",
        })

    nifty_sched = compute_expiry_schedule("NIFTY", today)
    sensex_sched = compute_expiry_schedule("SENSEX", today)
    if nifty_sched["next_monthly_expiry"] == today.isoformat():
        events.append({
            "name": "Monthly F&O Series Expiry",
            "event_date": today.isoformat(),
            "type": "EXPIRY",
            "impact": "VERY_HIGH",
            "description": "Monthly Nifty, BankNifty & Stock F&O settlement day; elevated rollover and pin-risk.",
        })
    elif nifty_sched["next_weekly_expiry"] == today.isoformat():
        events.append({
            "name": "NIFTY Weekly Expiry",
            "event_date": today.isoformat(),
            "type": "EXPIRY",
            "impact": "HIGH",
            "description": "Weekly index option expiry; intraday gamma & pinned-strike spikes possible.",
        })
    elif sensex_sched["next_weekly_expiry"] == today.isoformat():
        events.append({
            "name": "SENSEX Weekly Expiry",
            "event_date": today.isoformat(),
            "type": "EXPIRY",
            "impact": "MEDIUM",
            "description": "BSE SENSEX weekly derivatives settlement day.",
        })

    if nifty_sched["is_expiry_week"]:
        events.append({
            "name": "F&O Rollover Week",
            "event_date": nifty_sched["next_monthly_expiry"],
            "type": "EXPIRY",
            "impact": "MEDIUM",
            "description": f"Monthly expiry in {nifty_sched['dte_monthly']} calendar days ({nifty_sched['next_monthly_expiry']}). Monitor basis & rollover %.",
        })

    # Union Budget (Feb 1) & RBI MPC bi-monthly policy windows (Feb, Apr, Jun, Aug, Oct, Dec)
    if today.month == 2 and abs(today.day - 1) <= 1:
        events.append({
            "name": "Union Budget Session Window",
            "event_date": date(today.year, 2, 1).isoformat(),
            "type": "MACRO",
            "impact": "VERY_HIGH",
            "description": "Annual Union Budget fiscal & capex policy volatility window.",
        })

    # Dynamic RBI MPC typical first-week window (Feb, Apr, Jun, Aug, Oct, Dec: days 4-9)
    if today.month in (2, 4, 6, 8, 10, 12) and 4 <= today.day <= 9:
        events.append({
            "name": "RBI MPC Policy Window",
            "event_date": today.isoformat(),
            "type": "MACRO",
            "impact": "HIGH",
            "description": "RBI Monetary Policy Committee rate & liquidity stance decision window (rate-sensitives heightened risk).",
        })

    # India CPI inflation release window (12th or next trading day of every month)
    cpi_target = next_trading_day(date(today.year, today.month, 12))
    if abs((today - cpi_target).days) <= 1:
        events.append({
            "name": "India CPI Macro Print",
            "event_date": cpi_target.isoformat(),
            "type": "MACRO",
            "impact": "MEDIUM",
            "description": "MoSPI retail inflation release; impacts bond yields, Banks & FMCG.",
        })

    # MSCI Semi-Annual / Quarterly Rebalance (last trading day of Feb, May, Aug, Nov)
    if today.month in (2, 5, 8, 11):
        last_dom = date(today.year, today.month, calendar.monthrange(today.year, today.month)[1])
        msci_day = prev_trading_day(last_dom)
        if abs((today - msci_day).days) <= 2:
            events.append({
                "name": "MSCI Index Rebalance Window",
                "event_date": msci_day.isoformat(),
                "type": "REBALANCE",
                "impact": "MEDIUM",
                "description": f"Closing-bell MSCI passive flow rebalance window ({msci_day.isoformat()}); expect 15:00-15:30 IST block volume spikes.",
            })

    # FTSE Semi-Annual / Quarterly Rebalance (3rd Friday of Mar, Jun, Sep, Dec)
    if today.month in (3, 6, 9, 12):
        first_day = date(today.year, today.month, 1)
        first_fri_offset = (4 - first_day.weekday()) % 7
        third_fri = first_day + timedelta(days=first_fri_offset + 14)
        ftse_day = prev_trading_day(third_fri)
        if abs((today - ftse_day).days) <= 2:
            events.append({
                "name": "FTSE Index Rebalance Window",
                "event_date": ftse_day.isoformat(),
                "type": "REBALANCE",
                "impact": "MEDIUM",
                "description": f"FTSE semi-annual index rebalance adjustment window ({ftse_day.isoformat()}).",
            })

    return events
