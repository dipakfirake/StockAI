"""
StockAI Automated Phase & Endpoint Output Evaluation Harness (Evals).

Like ML out-of-sample evaluation (`ml_evaluator.py`), this module runs deterministic
assertions and invariant contracts across StockAI's live scoring, signal decoding,
macro regimes, causal leakage prevention, rate limits, cron isolation, and API endpoints,
producing a structured JSON scorecard (`evals_passed`, `total_evals`, `results`).
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pandas as pd


@dataclass
class EvalCaseResult:
    eval_id: str
    task_ref: str
    name: str
    passed: bool
    duration_ms: float
    details: str
    metrics: Dict[str, Any]


def _make_synthetic_ohlcv(n: int = 160, base_price: float = 1000.0, trend: float = 0.002) -> List[Dict[str, Any]]:
    rng = np.random.default_rng(42)
    candles: List[Dict[str, Any]] = []
    px = base_price
    start_dt = datetime(2026, 6, 1, 9, 15, tzinfo=timezone.utc)
    for i in range(n):
        ret = trend + rng.normal(0.0, 0.012)
        o = px
        c = max(5.0, o * (1.0 + ret))
        h = max(o, c) * (1.0 + abs(rng.normal(0.0, 0.005)))
        l = min(o, c) * max(0.5, 1.0 - abs(rng.normal(0.0, 0.005)))
        v = float(max(100000, int(1_000_000 * (1.0 + rng.normal(0.0, 0.25)))))
        dt = start_dt + timedelta(days=i)
        candles.append({
            "timestamp": dt.isoformat(),
            "open": round(o, 2),
            "high": round(h, 2),
            "low": round(l, 2),
            "close": round(c, 2),
            "volume": int(v),
        })
        px = c
    return candles


def _make_intraday_15m_2days() -> List[Dict[str, Any]]:
    ist = timezone(timedelta(hours=5, minutes=30))
    bars: List[Dict[str, Any]] = []
    px = 500.0
    for d_idx, day in enumerate([datetime(2026, 12, 3, 9, 15, tzinfo=ist), datetime(2026, 12, 4, 9, 15, tzinfo=ist)]):
        for k in range(20):
            ts = day + timedelta(minutes=15 * k)
            delta = (0.4 if k % 2 == 0 else -0.25) + d_idx * 0.1
            o = px
            c = max(10.0, o + delta)
            h = max(o, c) + 0.5
            l = min(o, c) - 0.5
            bars.append({
                "timestamp": ts.astimezone(timezone.utc).isoformat(),
                "open": round(o, 2),
                "high": round(h, 2),
                "low": round(l, 2),
                "close": round(c, 2),
                "volume": 50000 + k * 2500,
            })
            px = c
    return bars


async def run_phase0_eval_suite() -> Dict[str, Any]:
    """Execute all deterministic Phase 0 regression, contract, security, and ML pipeline evals."""
    t_suite = time.perf_counter()
    results: List[EvalCaseResult] = []

    def _rec(eval_id: str, task_ref: str, name: str, t0: float, ok: bool, details: str, metrics: Dict[str, Any] | None = None):
        results.append(EvalCaseResult(
            eval_id=eval_id,
            task_ref=task_ref,
            name=name,
            passed=bool(ok),
            duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            details=details,
            metrics=metrics or {},
        ))

    # EVAL-01 & EVAL-02: Feature Scaling Parity & Live Benchmark Macro Propagation
    t0 = time.perf_counter()
    try:
        from backend.services.ai_engine import ai_engine_service, set_benchmark_candles
        from backend.services.indicators import indicator_service
        from backend.services.ml.feature_engineering import FEATURE_NAMES, N_FEATURES

        stock_bars = _make_synthetic_ohlcv(160, 1200.0, 0.0015)
        nifty_bars = _make_synthetic_ohlcv(160, 25000.0, -0.0025)
        vix_bars = _make_synthetic_ohlcv(160, 24.0, 0.003)
        set_benchmark_candles(nifty_candles=nifty_bars, vix_candles=vix_bars)

        ind = indicator_service.compute_all(stock_bars)
        fv = ai_engine_service._build_feature_vector(ind, FEATURE_NAMES)
        idx_vix_norm = FEATURE_NAMES.index("vix_norm")
        idx_nifty_reg = FEATURE_NAMES.index("nifty_trend_regime")
        idx_rsi = FEATURE_NAMES.index("rsi_14")
        scaled_ok = (
            len(fv) == N_FEATURES
            and all(np.isfinite(x) and -10.0 <= x <= 10.0 for x in fv)
            and abs(fv[idx_rsi]) <= 2.5
            and abs(fv[idx_vix_norm]) > 0.05
            and abs(fv[idx_nifty_reg]) > 0.0
        )
        _rec("EVAL-01", "U-002,U-003", "Feature vector scaling & live Nifty/VIX benchmark propagation", t0, scaled_ok,
             f"dim={len(fv)}, rsi_scaled={fv[idx_rsi]:.3f}, vix_norm={fv[idx_vix_norm]:.3f}, nifty_reg={fv[idx_nifty_reg]:.4f}",
             {"n_features": len(fv), "vix_norm": round(fv[idx_vix_norm], 4)})
    except Exception as exc:
        _rec("EVAL-01", "U-002,U-003", "Feature vector scaling & live benchmark propagation", t0, False, repr(exc))

    # EVAL-02: Calibration rejects non-positive slope without fabricating slope=0.45
    t0 = time.perf_counter()
    try:
        from backend.services.ml.calibration import ProbabilityCalibrator

        cal = ProbabilityCalibrator(artifact_path="__nonexistent__.pkl")
        cal.head_calibrators = {}
        y_inv = np.array([0] * 100 + [1] * 100)
        p_inv = np.concatenate([np.linspace(0.6, 0.9, 100), np.linspace(0.1, 0.4, 100)])
        cal.fit(y_inv, p_inv, head_name="bad_inverted_head", method="platt")
        rejected = "bad_inverted_head" not in cal.head_calibrators
        _rec("EVAL-02", "U-020", "Calibration rejects inverted slopes without fake positive slope", t0, rejected,
             f"inverted_head_rejected={rejected}")
    except Exception as exc:
        _rec("EVAL-02", "U-020", "Calibration rejects inverted slopes", t0, False, repr(exc))

    # EVAL-03: SignalEngine SuperTrend string/int confluence
    t0 = time.perf_counter()
    try:
        from backend.services.signals import SignalEngine

        base_ind = {
            "close": 110.0, "rsi_14": 28.0, "stoch_k": 18.0, "cci_20": -120.0,
            "macd": {"macd": 2.0, "signal": 1.0, "histogram": 1.0},
            "ema_9": 108.0, "ema_21": 105.0, "ema_50": 100.0, "sma_50": 100.0, "sma_200": 95.0,
            "bb": {"upper": 120.0, "middle": 112.0, "lower": 110.0},
            "adx_14": 28.0, "atr_14": 2.5,
        }
        sig_no_st = SignalEngine.evaluate(dict(base_ind), "TEST")[0]
        sig_str_st = SignalEngine.evaluate({**base_ind, "supertrend": {"value": 102.0, "direction": "up"}}, "TEST")[0]
        st_fired = (
            "SuperTrend confirms Bullish trend" in sig_str_st["reason"]
            or sig_str_st["composite_rating"] >= sig_no_st["composite_rating"]
        )
        # Ensure rating didn't drop and string direction worked even when below 100 cap
        base_mid = {**base_ind, "rsi_14": 55.0, "stoch_k": 55.0, "cci_20": 20.0, "bb": {"upper": 120.0, "middle": 110.0, "lower": 100.0}, "adx_14": 20.0}
        mid_plain = SignalEngine.evaluate(dict(base_mid), "TEST")[0]["composite_rating"]
        mid_st = SignalEngine.evaluate({**base_mid, "supertrend": {"value": 105.0, "direction": "up"}}, "TEST")[0]["composite_rating"]
        diff_ok = abs((mid_st - mid_plain) - 8.0) < 0.01
        _rec("EVAL-03", "U-004", "SignalEngine SuperTrend string 'up'/'down' confluence", t0, st_fired and diff_ok,
             f"mid_plain={mid_plain}, mid_with_supertrend_up={mid_st}, boost={mid_st - mid_plain:.1f}")
    except Exception as exc:
        _rec("EVAL-03", "U-004", "SignalEngine SuperTrend confluence", t0, False, repr(exc))

    # EVAL-04: Options NO_TRADE_* always returns action='HOLD', deterministic OI & updated lot sizes
    t0 = time.perf_counter()
    try:
        from backend.services.options_engine import OptionsChainGenerator
        from backend.services.options_intelligence import options_intelligence

        c1 = OptionsChainGenerator.generate_chain("NIFTY", 25900.0, 15.0)
        c2 = OptionsChainGenerator.generate_chain("NIFTY", 25900.0, 15.0)
        lot_ok = (OptionsChainGenerator.get_lot_size("NIFTY") == 75 and OptionsChainGenerator.get_lot_size("RELIANCE.NS") == 500)
        det_ok = (c1["chain"][15]["CE"]["openInterest"] == c2["chain"][15]["CE"]["openInterest"]) and c1.get("is_simulated_chain") is True
        bars90 = _make_synthetic_ohlcv(90, 2500.0, 0.002)
        banned_res = options_intelligence.analyze_option_setup(
            symbol="RELIANCE.NS", spot_price=2800.0, candles=bars90, vix_level=16.0, fno_ban_active=True
        )
        hold_ok = (banned_res is not None and banned_res["verdict"] == "NO_TRADE_FNO_BAN" and banned_res["action"] == "HOLD")
        _rec("EVAL-04", "U-012,U-026,HOLD", "Options lot size sync, deterministic chain & NO_TRADE->HOLD invariant", t0,
             lot_ok and det_ok and hold_ok,
             f"lot_ok={lot_ok}, deterministic_oi={det_ok}, no_trade_action={banned_res['action'] if banned_res else None}")
    except Exception as exc:
        _rec("EVAL-04", "U-012,U-026,HOLD", "Options chain & NO_TRADE HOLD invariant", t0, False, repr(exc))

    # EVAL-05: Intraday Bar-0 Opening Range zero-lookahead causality
    t0 = time.perf_counter()
    try:
        from backend.services.ml.intraday_engine import extract_intraday_feature_frame

        bars_a = _make_intraday_15m_2days()
        bars_b = [dict(x) for x in bars_a]
        # Mutate Day-1 Bar-1 (index 1) and Day-2 Bar-1 (index 21) wildly high
        bars_b[1]["high"] = bars_b[1]["high"] * 1.45
        bars_b[21]["high"] = bars_b[21]["high"] * 1.45
        fa = extract_intraday_feature_frame(pd.DataFrame(bars_a))
        fb = extract_intraday_feature_frame(pd.DataFrame(bars_b))
        bar0_a = fa.iloc[0]["orb_pos"]
        bar0_b = fb.iloc[0]["orb_pos"]
        bar20_a = fa.iloc[20]["orb_pos"]
        bar20_b = fb.iloc[20]["orb_pos"]
        causal_ok = abs(float(bar0_a - bar0_b)) < 1e-9 and abs(float(bar20_a - bar20_b)) < 1e-9
        _rec("EVAL-05", "U-015", "Intraday Bar-0 ORB zero-lookahead invariance", t0, causal_ok,
             f"day1_bar0_diff={abs(float(bar0_a - bar0_b)):.2e}, day2_bar0_diff={abs(float(bar20_a - bar20_b)):.2e}")
    except Exception as exc:
        _rec("EVAL-05", "U-015", "Intraday Bar-0 ORB causality", t0, False, repr(exc))

    # EVAL-06: Swing Audit T2 Pyramiding Default False + Stage-3 Runner Breathing Room
    t0 = time.perf_counter()
    try:
        from backend.services.swing_audit_service import _get_swing_algo_settings

        mock_db = AsyncMock()
        s = await _get_swing_algo_settings(mock_db)
        pyramiding_off = (s.get("enable_t2_pyramiding") is False)
        _rec("EVAL-06", "U-013", "Swing Audit disables loss-making T2 pyramiding by default", t0, pyramiding_off,
             f"default_enable_t2_pyramiding={s.get('enable_t2_pyramiding')}")
    except Exception as exc:
        _rec("EVAL-06", "U-013", "Swing Audit T2 pyramiding default", t0, False, repr(exc))

    # EVAL-07: Queue B attribution matches real SwingTradeAudit fields
    t0 = time.perf_counter()
    try:
        from types import SimpleNamespace
        from backend.services.ml.queue_b_optimizer import compute_live_audit_attribution

        sample_audits = [
            SimpleNamespace(sector="IT & Technology", status="TARGET_2_ACHIEVED", profit_loss_pct=Decimal("6.50"), notes=""),
            SimpleNamespace(sector="IT & Technology", status="TARGET_3_ACHIEVED", profit_loss_pct=Decimal("10.20"), notes=""),
            SimpleNamespace(sector="IT & Technology", status="STOPPED_IN_PROFIT", profit_loss_pct=Decimal("2.10"), notes=""),
            SimpleNamespace(sector="IT & Technology", status="TARGET_1_ACHIEVED", profit_loss_pct=Decimal("4.00"), notes=""),
        ]
        attr = compute_live_audit_attribution(sample_audits)
        it_stats = attr["sectors"].get("IT & Technology", {})
        mult = attr["recommended_sector_multipliers"].get("IT & Technology", 0.0)
        ok_attr = (it_stats.get("count") == 4 and it_stats.get("win_rate_pct") == 100.0 and mult > 1.0)
        _rec("EVAL-07", "U-017", "Queue B attribution reads profit_loss_pct & TARGET_1/2/3 statuses", t0, ok_attr,
             f"it_win_rate={it_stats.get('win_rate_pct')}, avg_ret={it_stats.get('avg_return_pct')}, mult={mult}")
    except Exception as exc:
        _rec("EVAL-07", "U-017", "Queue B attribution schema alignment", t0, False, repr(exc))

    # EVAL-08: Sentinel SYS-005 reports PASSED for 48 features
    t0 = time.perf_counter()
    try:
        from backend.services.system_validator import system_validator

        sys005 = await system_validator.test_ml_pipeline_bounds()
        ok_sys = (sys005.status == "PASSED" and (sys005.telemetry or {}).get("feature_count") == 48)
        _rec("EVAL-08", "U-024", "Sentinel SYS-005 validates 48 features with PASSED", t0, ok_sys,
             f"status={sys005.status}, details={sys005.details}")
    except Exception as exc:
        _rec("EVAL-08", "U-024", "Sentinel SYS-005 feature dimension health", t0, False, repr(exc))

    # EVAL-09: Fyers Daily Quota Hard Ledger (2800 BG / 3500 Hard Cap)
    t0 = time.perf_counter()
    try:
        from backend.services.market_data import MarketDataService, get_current_ist_time

        ist_day = get_current_ist_time().strftime("%Y-%m-%d")
        prev_counts = dict(MarketDataService._fyers_daily_counts)
        prev_ts = list(MarketDataService._fyers_request_timestamps)
        prev_last = MarketDataService._last_fyers_request_time
        try:
            MarketDataService._fyers_request_timestamps = []
            MarketDataService._last_fyers_request_time = 0.0
            MarketDataService._fyers_daily_counts = {ist_day: 2800}
            with patch("backend.core.cache.get_redis", side_effect=RuntimeError("offline")):
                bg_allowed = await MarketDataService.check_and_record_fyers_rate_budget(priority=2)
                p0_allowed = await MarketDataService.check_and_record_fyers_rate_budget(priority=0)
            MarketDataService._fyers_daily_counts = {ist_day: 3500}
            with patch("backend.core.cache.get_redis", side_effect=RuntimeError("offline")):
                hard_blocked = not (await MarketDataService.check_and_record_fyers_rate_budget(priority=0))
            ok_quota = (not bg_allowed) and p0_allowed and hard_blocked
        finally:
            MarketDataService._fyers_daily_counts = prev_counts
            MarketDataService._fyers_request_timestamps = prev_ts
            MarketDataService._last_fyers_request_time = prev_last
        _rec("EVAL-09", "U-008", "Fyers daily quota blocks Priority-2 at 2800 while preserving Priority-0 until 3500", t0, ok_quota,
             f"bg_blocked_at_2800={not bg_allowed}, p0_allowed={p0_allowed}, hard_blocked_at_3500={hard_blocked}")
    except Exception as exc:
        _rec("EVAL-09", "U-008", "Fyers daily quota enforcement", t0, False, repr(exc))

    # EVAL-10: Groq 429 Model Cascade & RAG Option Stopwords
    t0 = time.perf_counter()
    try:
        from backend.services.groq_service import GroqService
        from backend.services.rag_service import FinancialRAGService

        mock_resp_429 = MagicMock(status_code=429, text="rate limit")
        mock_resp_200 = MagicMock(status_code=200)
        mock_resp_200.json.return_value = {
            "choices": [{"message": {"content": "Support ₹100, Resistance ₹110."}}],
            "usage": {"total_tokens": 45},
        }
        calls = []

        async def _fake_post(url, json=None, headers=None):
            calls.append((json or {}).get("model"))
            return mock_resp_429 if len(calls) == 1 else mock_resp_200

        fake_client = AsyncMock()
        fake_client.post = _fake_post
        fake_ctx = AsyncMock()
        fake_ctx.__aenter__.return_value = fake_client

        gs = GroqService()
        with patch("backend.services.groq_service.settings.GROQ_API_KEY", "gsk-eval-test-key-12345"), \
             patch("backend.services.groq_service.settings.GROQ_MODEL", "llama-3.3-70b-versatile"), \
             patch("httpx.AsyncClient", return_value=fake_ctx):
            out = await gs.generate_completion("sys", "usr")

        rag = FinancialRAGService()
        i_tmpv, e_tmpv = rag.extract_intent_and_entity("Analyze TMPV swing target")
        i_ltm, e_ltm = rag.extract_intent_and_entity("What about LTM?")
        ok_groq = (out is not None and out.get("success") is True and len(calls) >= 2 and calls[1] == "llama-3.1-8b-instant")
        ok_rag = (e_tmpv == "TMPV.NS" and e_ltm == "LTM.NS")
        _rec("EVAL-10", "U-018,U-022", "Groq 429 cascade to 8B-instant & RAG active tickers", t0, ok_groq and ok_rag,
             f"cascade={calls}, tmpv={e_tmpv}, ltm={e_ltm}")
    except Exception as exc:
        _rec("EVAL-10", "U-018,U-022", "Groq 429 cascade & RAG tickers", t0, False, repr(exc))

    total_passed = sum(1 for r in results if r.passed)
    return {
        "suite": "PHASE_0_CORE_EVALS",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "total_evals": len(results),
        "evals_passed": total_passed,
        "evals_failed": len(results) - total_passed,
        "pass_rate_pct": round((total_passed / max(1, len(results))) * 100.0, 1),
        "duration_ms": round((time.perf_counter() - t_suite) * 1000.0, 2),
        "results": [asdict(r) for r in results],
    }
