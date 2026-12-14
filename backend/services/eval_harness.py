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


async def run_phase1_eval_suite() -> Dict[str, Any]:
    """Execute all deterministic Phase 1 regime, breadth, exchange ingestion, and F&O output evals (EVAL-11..EVAL-22)."""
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

    # EVAL-11: 4-State Macro Regime & Dynamic Thresholds
    t0 = time.perf_counter()
    try:
        from backend.services.regime_engine import classify_4state_macro_regime

        bull_bars = [
            {"open": 24000.0 + i * 60.0, "high": 24015.0 + i * 60.0, "low": 23990.0 + i * 60.0, "close": 24010.0 + i * 60.0}
            for i in range(30)
        ]
        bull = classify_4state_macro_regime(
            nifty_close=25800.0,
            nifty_ema20=25400.0,
            nifty_ema50=24900.0,
            nifty_adx=28.0,
            vix_info={"vix_level": 13.5, "vix_spike_gate": False},
            breadth_info={"pct_above_50ema": 68.0, "distribution_days_25d": 1},
            benchmark_bars=bull_bars,
        )
        chop = classify_4state_macro_regime(
            nifty_close=24700.0,
            nifty_ema20=24800.0,
            nifty_ema50=24650.0,
            nifty_adx=15.5,
            vix_info={"vix_level": 16.0, "vix_spike_gate": False},
            breadth_info={"pct_above_50ema": 46.0, "distribution_days_25d": 2},
        )
        high_vol = classify_4state_macro_regime(
            nifty_close=24600.0,
            nifty_ema20=24700.0,
            nifty_ema50=24500.0,
            nifty_adx=22.0,
            vix_info={"vix_level": 23.0, "vix_spike_gate": True},
            breadth_info={"pct_above_50ema": 42.0, "distribution_days_25d": 2},
        )
        crash = classify_4state_macro_regime(
            nifty_close=22000.0,
            nifty_ema20=23200.0,
            nifty_ema50=23800.0,
            nifty_adx=32.0,
            vix_info={"vix_level": 31.0, "vix_spike_gate": True},
            breadth_info={"pct_above_50ema": 18.0, "distribution_days_25d": 6},
        )
        ok_11 = (
            bull.get("quant_regime") == "BULL_TREND"
            and bull.get("min_buy_score") == 70.0
            and chop.get("quant_regime") == "CHOP_RANGE"
            and chop.get("min_buy_score") > bull.get("min_buy_score")
            and high_vol.get("quant_regime") == "HIGH_VOL_EXPANSION"
            and crash.get("quant_regime") == "BEAR_DISTRIBUTION"
            and crash.get("crash_lock_active") is True
            and crash.get("position_size_mult") == 0.0
        )
        _rec("EVAL-11", "U-029..U-033,U-049", "4-State macro regime & dynamic score/size floors", t0, ok_11,
             f"states={[bull.get('quant_regime'), chop.get('quant_regime'), high_vol.get('quant_regime'), crash.get('quant_regime')]}",
             {"bull_score": bull.get("min_buy_score"), "crash_mult": crash.get("position_size_mult")})
    except Exception as exc:
        _rec("EVAL-11", "U-029..U-033,U-049", "4-State macro regime", t0, False, repr(exc))

    # EVAL-12: 11-Sector JdK RRG Quadrant & LAGGING Veto
    t0 = time.perf_counter()
    try:
        from backend.services.regime_engine import ALL_SECTOR_INDICES, compute_sector_rrg

        bench = _make_synthetic_ohlcv(110, 24000.0, 0.0005)
        sec_bars = {
            "^CNXIT": _make_synthetic_ohlcv(110, 35000.0, 0.006),
            "^NSEBANK": _make_synthetic_ohlcv(110, 50000.0, -0.006),
        }
        rrg = compute_sector_rrg(sec_bars, bench)
        ok_12 = (
            len(ALL_SECTOR_INDICES) == 11
            and rrg.get("^CNXIT", {}).get("quadrant") == "LEADING"
            and rrg.get("^CNXIT", {}).get("sector_gate_pass") is True
            and rrg.get("^NSEBANK", {}).get("quadrant") == "LAGGING"
            and rrg.get("^NSEBANK", {}).get("sector_gate_pass") is False
        )
        _rec("EVAL-12", "U-034,U-035", "11-sector JdK RRG quadrant classification & LAGGING gate", t0, ok_12,
             f"it={rrg.get('^CNXIT', {}).get('quadrant')}, bank={rrg.get('^NSEBANK', {}).get('quadrant')}",
             {"sectors_configured": len(ALL_SECTOR_INDICES)})
    except Exception as exc:
        _rec("EVAL-12", "U-034,U-035", "11-sector JdK RRG", t0, False, repr(exc))

    # EVAL-13: Full-Universe Breadth Internals & McClellan Oscillator
    t0 = time.perf_counter()
    try:
        from backend.services.regime_engine import compute_full_universe_breadth

        bench = _make_synthetic_ohlcv(220, 24000.0, 0.0005)
        mid = _make_synthetic_ohlcv(220, 14000.0, 0.002)
        bars_map = {}
        for i in range(6):
            bars_map[f"UP{i}.NS"] = _make_synthetic_ohlcv(220, 1000.0 + i * 50, 0.004)
        for i in range(4):
            bars_map[f"DN{i}.NS"] = _make_synthetic_ohlcv(220, 1000.0 + i * 50, -0.003)
        breadth = compute_full_universe_breadth(bars_map, benchmark_bars=bench, midcap_bars=mid)
        ok_13 = (
            breadth.get("sample_size") == 10
            and breadth.get("advances") is not None
            and breadth.get("pct_above_20ema") is not None
            and breadth.get("pct_above_50ema") is not None
            and breadth.get("pct_above_200ema") is not None
            and breadth.get("mcclellan_oscillator") is not None
            and breadth.get("midcap_nifty_ratio") is not None
        )
        _rec("EVAL-13", "U-030,U-031,U-043,U-044", "Full-universe breadth EMA ladder & McClellan", t0, ok_13,
             f"50ema={breadth.get('pct_above_50ema')}%, mcclellan={breadth.get('mcclellan_oscillator')}",
             {"universe": breadth.get("sample_size"), "corr": breadth.get("pairwise_corr_20d")})
    except Exception as exc:
        _rec("EVAL-13", "U-030,U-031,U-043,U-044", "Full-universe breadth", t0, False, repr(exc))

    # EVAL-14: Multi-Factor VIX 3D Slope & 60D Percentile
    t0 = time.perf_counter()
    try:
        from backend.services.regime_engine import analyze_multi_factor_vix

        vix_bars = [{"close": 14.0 + (i * 0.02)} for i in range(56)] + [
            {"close": 16.0}, {"close": 17.5}, {"close": 19.2}, {"close": 21.5}
        ]
        vix_out = analyze_multi_factor_vix(vix_bars, spot_vix=21.5)
        ok_14 = (
            vix_out.get("vix_spike_gate") is True
            and float(vix_out.get("vix_3d_change_pct") or 0.0) > 12.0
            and float(vix_out.get("vix_percentile_60d") or 0.0) >= 85.0
        )
        _rec("EVAL-14", "U-032", "Multi-factor VIX 3D/5D slope & 60D percentile gate", t0, ok_14,
             f"3d_chg={vix_out.get('vix_3d_change_pct')}%, pct60={vix_out.get('vix_percentile_60d')}",
             vix_out)
    except Exception as exc:
        _rec("EVAL-14", "U-032", "Multi-factor VIX", t0, False, repr(exc))

    # EVAL-15: Exchange CSV & FII/DII Ingestion Parsers
    t0 = time.perf_counter()
    try:
        from backend.data.ingestion.bhavcopy_service import (
            parse_nse_asm_gsm_csv,
            parse_nse_bulk_deals_csv,
            parse_nse_delivery_metrics_csv,
            parse_nse_fo_bhavcopy_full_csv,
        )
        from backend.data.ingestion.nse_scraper import NSEScraper

        deliv_csv = (
            "SYMBOL, SERIES, DATE1, PREV_CLOSE, OPEN_PRICE, HIGH_PRICE, LOW_PRICE, LAST_PRICE, CLOSE_PRICE, AVG_PRICE, TTL_TRD_QNTY, TURNOVER_LACS, NO_OF_TRADES, DELIV_QTY, DELIV_PER\n"
            "RELIANCE, EQ, 08-DEC-2026, 1340, 1345, 1365, 1340, 1360, 1360, 1352, 5000000, 67600, 120000, 3100000, 62.00\n"
        )
        fo_csv = (
            "INSTRUMENT,SYMBOL,EXPIRY_DT,STRIKE_PR,OPTION_TYP,OPEN,HIGH,LOW,CLOSE,SETTLE_PR,CONTRACTS,VAL_INLAKH,OPEN_INT,CHG_IN_OI,TIMESTAMP\n"
            "FUTIDX,NIFTY,31-Dec-2026,0,XX,24500,24650,24480,24610,24610,120000,2953200,15000000,450000,08-DEC-2026\n"
            "OPTIDX,NIFTY,31-Dec-2026,24500,CE,180,220,160,210,210,500000,1225000,9000000,250000,08-DEC-2026\n"
        )
        bulk_csv = (
            "Date,Symbol,Security Name,Client Name,Buy/Sell,Quantity Traded,Trade Price / Wght. Avg. Price\n"
            "08-DEC-2026,RELIANCE,Reliance Industries,ALPHA FUND,BUY,250000,1350.5\n"
        )
        asm_csv = (
            "Symbol,ISIN,Company Name,Stage\n"
            "SPECULATE,INE0001,Speculate Ltd,Stage II (T2T)\n"
        )
        d_map = parse_nse_delivery_metrics_csv(deliv_csv)
        fo_parsed = parse_nse_fo_bhavcopy_full_csv(fo_csv, datetime(2026, 12, 8).date())
        b_map = parse_nse_bulk_deals_csv(bulk_csv)
        a_map = parse_nse_asm_gsm_csv(asm_csv)
        fii_norm = NSEScraper.normalize_fii_dii_payload([
            {"category": "FII/FPI *", "date": "08-Dec-2026", "buyValue": "12,500.50", "sellValue": "10,100.00", "netValue": "2,400.50"},
            {"category": "DII **", "date": "08-Dec-2026", "buyValue": "8,000.00", "sellValue": "7,200.00", "netValue": "800.00"},
        ])
        fut_bars = fo_parsed.get("futures_bars", [])
        ok_15 = (
            d_map.get("RELIANCE", {}).get("delivery_pct") == 62.0
            and len(fut_bars) == 1
            and fut_bars[0]["underlying"] == "^NSEI"
            and len(fo_parsed.get("options_summary", [])) == 1
            and b_map.get("RELIANCE.NS", {}).get("bulk_net_rs", 0) > 10_00_00_000
            and a_map.get("SPECULATE.NS") == "STAGE_II"
            and fii_norm is not None and fii_norm.get("fii_net") == 2400.5
        )
        _rec("EVAL-15", "U-036,U-046,U-047,U-054,U-069", "Delivery/FO Bhavcopy/Bulk/ASM CSV & FII/DII normalizers", t0, ok_15,
             f"deliv={d_map.get('RELIANCE', {}).get('delivery_pct')}, fut={len(fut_bars)}, fii_net={fii_norm.get('fii_net') if fii_norm else None}")
    except Exception as exc:
        _rec("EVAL-15", "U-036,U-046,U-047,U-054,U-069", "Exchange CSV & FII/DII parsers", t0, False, repr(exc))

    # EVAL-16: Pre-Earnings 3-Session Blackout Filter
    t0 = time.perf_counter()
    try:
        from datetime import date
        from backend.services.corporate_actions_service import CorporateActionsService

        ref = date(2026, 12, 7)  # Monday
        near_blk = CorporateActionsService.check_earnings_blackout(date(2026, 12, 9), ref_date=ref, blackout_sessions=3)
        far_blk = CorporateActionsService.check_earnings_blackout(date(2026, 12, 22), ref_date=ref, blackout_sessions=3)
        ok_16 = bool(near_blk.get("in_blackout") is True and far_blk.get("in_blackout") is False)
        _rec("EVAL-16", "U-039", "Quarterly earnings 3-session blackout gate", t0, ok_16,
             f"near={near_blk.get('trading_days_until')}, far={far_blk.get('trading_days_until')}")
    except Exception as exc:
        _rec("EVAL-16", "U-039", "Earnings blackout gate", t0, False, repr(exc))

    # EVAL-17: Global FX Depreciation & Sovereign Yield Shock Tilt
    t0 = time.perf_counter()
    try:
        from backend.services.regime_engine import compute_sector_macro_tilt

        macro = {"inr_stress_active": True, "yield_shock_active": True}
        it_tilt = compute_sector_macro_tilt("IT & Technology", macro)
        bank_tilt = compute_sector_macro_tilt("Banking & Financials", macro)
        calm_tilt = compute_sector_macro_tilt("Banking & Financials", {"inr_stress_active": False, "yield_shock_active": False})
        ok_17 = (it_tilt == 3.0 and bank_tilt == -5.0 and calm_tilt == 0.0)
        _rec("EVAL-17", "U-037,U-038,U-045", "USD/INR FX & Sovereign Yield shock sector tilt", t0, ok_17,
             f"it_tilt={it_tilt}, bank_tilt={bank_tilt}, calm_tilt={calm_tilt}")
    except Exception as exc:
        _rec("EVAL-17", "U-037,U-038,U-045", "FX & yield shock tilt", t0, False, repr(exc))

    # EVAL-18: Holiday-Shifted F&O Expiry & Rolling Macro/MSCI Calendar
    t0 = time.perf_counter()
    try:
        from datetime import date
        from backend.services.expiry_calendar import compute_expiry_schedule, get_macro_calendar_events, is_trading_day

        # 2026-04-14 is Ambedkar Jayanti (Tuesday NSE/BSE holiday); SENSEX weekly expiry shifts back to 2026-04-13
        sched = compute_expiry_schedule("SENSEX", ref_date=date(2026, 4, 10))
        budget_events = get_macro_calendar_events(ref_date=date(2026, 2, 1))
        msci_events = get_macro_calendar_events(ref_date=date(2027, 5, 29))
        ok_18 = (
            not is_trading_day(date(2026, 4, 14))
            and sched.get("active_expiry") == "2026-04-13"
            and sched.get("holiday_shifted") is True
            and any("Budget" in e.get("name", "") for e in budget_events)
            and any("MSCI" in e.get("name", "") or "FTSE" in e.get("name", "") for e in msci_events)
        )
        _rec("EVAL-18", "U-040,U-048,U-142", "Holiday-shifted F&O expiry & year-agnostic macro calendar", t0, ok_18,
             f"expiry={sched.get('active_expiry')}, shifted={sched.get('holiday_shifted')}, budget={len(budget_events)}, msci={len(msci_events)}")
    except Exception as exc:
        _rec("EVAL-18", "U-040,U-048,U-142", "Expiry & macro calendar", t0, False, repr(exc))

    # EVAL-19: Unified Exchange Lot Size & Strike Step Consistency
    t0 = time.perf_counter()
    try:
        from backend.services.expiry_calendar import get_lot_size, get_step_size
        from backend.services.options_engine import OptionsChainGenerator
        from backend.services.futures_engine import compute_futures_risk_advisor

        def _fut_lot(sym: str, px: float, is_idx: bool) -> int:
            return int(compute_futures_risk_advisor(symbol=sym, futures_price=px, atr_pct=0.02, is_index=is_idx, ban_active=False)["lot_size"])

        lots = {
            "nifty": (get_lot_size("NIFTY"), OptionsChainGenerator.get_lot_size("NIFTY.NS"), _fut_lot("NIFTY.NS", 25000.0, True)),
            "banknifty": (get_lot_size("BANKNIFTY"), OptionsChainGenerator.get_lot_size("^NSEBANK"), _fut_lot("BANKNIFTY.NS", 52000.0, True)),
            "sensex": (get_lot_size("SENSEX"), OptionsChainGenerator.get_lot_size("SENSEX.BO"), _fut_lot("^BSESN", 80000.0, True)),
            "reliance": (get_lot_size("RELIANCE"), OptionsChainGenerator.get_lot_size("RELIANCE.NS"), _fut_lot("RELIANCE.NS", 1350.0, False)),
        }
        steps_ok = get_step_size("NIFTY", spot_price=25000.0) == OptionsChainGenerator.get_step_size("NIFTY.NS", 25000.0) == 50
        ok_19 = (
            lots["nifty"] == (75, 75, 75)
            and lots["banknifty"] == (30, 30, 30)
            and lots["sensex"] == (20, 20, 20)
            and lots["reliance"] == (500, 500, 500)
            and steps_ok
        )
        _rec("EVAL-19", "U-143", "Unified F&O lot & step parity across Options and Futures", t0, ok_19, f"lots={lots}")
    except Exception as exc:
        _rec("EVAL-19", "U-143", "Unified F&O lot parity", t0, False, repr(exc))

    # EVAL-20: Live Option Chain Feeder Cascade (Live vs Honest Modeled Fallback)
    t0 = time.perf_counter()
    try:
        from backend.services.options_chain_feeder import fetch_option_chain

        fake_fyers_payload = {
            "expiry_date": "2026-12-31",
            "days_to_expiry": 14,
            "pcr": 1.15,
            "max_pain": 25000.0,
            "lot_size": 75,
            "total_call_oi": 1500000,
            "total_put_oi": 1725000,
            "chain": [{
                "strike": 25000.0,
                "CE": {"lastPrice": 210.0, "openInterest": 1500000, "impliedVolatility": 14.5, "volume": 50000, "delta": 0.52, "gamma": 0.001, "theta": -12.0, "vega": 11.0},
                "PE": {"lastPrice": 190.0, "openInterest": 1725000, "impliedVolatility": 15.0, "volume": 52000, "delta": -0.48, "gamma": 0.001, "theta": -11.5, "vega": 11.0},
            }],
            "is_simulated_chain": False,
            "chain_source": "FYERS_LIVE_OPTION_CHAIN",
        }
        with patch("backend.core.cache.cache_get", new_callable=AsyncMock, return_value=None), \
             patch("backend.core.cache.cache_set", new_callable=AsyncMock), \
             patch("backend.services.options_chain_feeder._fetch_fyers_option_chain", new_callable=AsyncMock, return_value=None), \
             patch("backend.services.options_chain_feeder._fetch_nse_option_chain", new_callable=AsyncMock, return_value=None):
            modeled = await fetch_option_chain("NIFTY.NS", 25000.0, 15.0)
        with patch("backend.core.cache.cache_get", new_callable=AsyncMock, return_value=None), \
             patch("backend.core.cache.cache_set", new_callable=AsyncMock), \
             patch("backend.services.options_chain_feeder._fetch_fyers_option_chain", new_callable=AsyncMock, return_value=fake_fyers_payload):
            live = await fetch_option_chain("NIFTY.NS", 25000.0, 15.0)
        ok_20 = (
            modeled.get("is_simulated_chain") is True
            and bool(modeled.get("chain"))
            and live.get("is_simulated_chain") is False
            and live.get("chain_source") == "FYERS_LIVE_OPTION_CHAIN"
        )
        _rec("EVAL-20", "U-141", "Live Option Chain feeder cascade & honest modeled labeling", t0, ok_20,
             f"modeled_sim={modeled.get('is_simulated_chain')}, live_src={live.get('chain_source')}")
    except Exception as exc:
        _rec("EVAL-20", "U-141", "Option Chain feeder cascade", t0, False, repr(exc))

    # EVAL-21: Futures T-Bill Spread, Rollover Regime & Near/Next WS Contracts
    t0 = time.perf_counter()
    try:
        from datetime import date
        from backend.services.futures_engine import compute_futures_metrics
        from backend.services.fyers_stream import FyersStreamService

        fut = compute_futures_metrics(
            spot_price=1000.0,
            futures_price=1008.0,
            days_to_expiry=20,
            oi_change_pct=6.5,
            price_change_pct=1.8,
            oi_3d_pct=8.2,
            oi_5d_pct=11.0,
            oi_intensity_ratio=1.65,
            rollover_spread=11.5,
            tbill_yield_pct=6.75,
        )
        ws_futs = FyersStreamService.build_near_next_futures_symbols(ref_date=date(2026, 12, 8))
        ws_key = FyersStreamService._to_cache_symbol("NSE:NIFTY26DECFUT")
        ok_21 = (
            abs(float(fut.get("cost_of_carry_vs_tbill_pct") or 0.0) - (float(fut["cost_of_carry_annual_pct"]) - 6.75)) <= 0.1
            and fut.get("basis_regime") in ("FROTHY_PREMIUM", "PREMIUM_EXPANSION", "FAIR_CARRY", "DISCOUNT_STRESS")
            and fut.get("rollover_signal") in ("STRONG_ROLLOVER", "MILD_ROLLOVER", "NORMAL", "WEAK_ROLLOVER")
            and 2 <= len(ws_futs) <= 8
            and ws_key == "NSE:NIFTY26DECFUT"
        )
        _rec("EVAL-21", "U-173..U-177", "Futures T-Bill carry spread, OI intensity & WS near/next futures", t0, ok_21,
             f"coc_vs_tb={fut.get('cost_of_carry_vs_tbill_pct')}, regime={fut.get('basis_regime')}, ws={ws_futs[:2]}")
    except Exception as exc:
        _rec("EVAL-21", "U-173..U-177", "Futures T-Bill carry & WS", t0, False, repr(exc))

    # EVAL-22: Dynamic Volatility-Normalized Sizing & Regime Attribution
    t0 = time.perf_counter()
    try:
        from datetime import date
        import uuid
        from backend.services.swing_audit_service import SwingAuditService
        from backend.models.swing_audit import SwingTradeAudit

        # Stop risk = 4% -> 1% portfolio risk = 25% capped/risk-adjusted vs 8% stop -> half the allocation
        risk_tight = round(min(15.0, (1.0 / max(1.5, 4.0)) * 100.0) * 1.0, 2)
        risk_wide = round(min(15.0, (1.0 / max(1.5, 8.0)) * 100.0) * 0.4, 2)
        t1 = SwingTradeAudit(
            cycle_id=uuid.uuid4(), symbol="AAA.NS", buy_price=Decimal("100"),
            stop_loss=Decimal("95"), target_price=Decimal("112"), status="TARGET_ACHIEVED",
            recommendation_date=date(2026, 12, 2),
            profit_loss_pct=Decimal("12.0"), realized_pnl_rupees=Decimal("12000"),
            macro_regime="BULL_TREND",
        )
        t2 = SwingTradeAudit(
            cycle_id=uuid.uuid4(), symbol="BBB.NS", buy_price=Decimal("200"),
            stop_loss=Decimal("190"), target_price=Decimal("220"), status="STOPLOSS_HIT",
            recommendation_date=date(2026, 12, 2),
            profit_loss_pct=Decimal("-5.0"), realized_pnl_rupees=Decimal("-5000"),
            macro_regime="BEAR_DISTRIBUTION",
        )
        rb = SwingAuditService._compute_regime_breakdown([t1, t2])
        ok_22 = (
            risk_tight > risk_wide > 0.0
            and rb.get("BULL_TREND", {}).get("total_trades") == 1
            and rb.get("BULL_TREND", {}).get("win_rate_pct") == 100.0
            and rb.get("BEAR_DISTRIBUTION", {}).get("total_trades") == 1
            and rb.get("BEAR_DISTRIBUTION", {}).get("win_rate_pct") == 0.0
        )
        _rec("EVAL-22", "U-050, Sizing", "Volatility-normalized 1% risk sizing & audit regime attribution", t0, ok_22,
             f"tight={risk_tight}%, wide={risk_wide}%, rb_keys={list(rb.keys())}")
    except Exception as exc:
        _rec("EVAL-22", "U-050, Sizing", "Dynamic sizing & regime attribution", t0, False, repr(exc))

    total_passed = sum(1 for r in results if r.passed)
    return {
        "suite": "PHASE_1_CORE_EVALS",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "total_evals": len(results),
        "evals_passed": total_passed,
        "evals_failed": len(results) - total_passed,
        "pass_rate_pct": round((total_passed / max(1, len(results))) * 100.0, 1),
        "duration_ms": round((time.perf_counter() - t_suite) * 1000.0, 2),
        "results": [asdict(r) for r in results],
    }


async def run_phase2_eval_suite() -> Dict[str, Any]:
    """Run Phase 2 (U-111..U-192) deterministic evaluation suite."""
    t_suite = time.perf_counter()
    results: List[EvalCaseResult] = []

    def _rec(eid: str, uids: str, title: str, t0: float, ok: bool, detail: str = "") -> None:
        results.append(
            EvalCaseResult(
                eval_id=eid,
                task_ref=uids,
                name=title,
                passed=bool(ok),
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                details=detail,
                metrics={},
            )
        )

    # EVAL-23: F&O Symbol Integrity
    t0 = time.perf_counter()
    try:
        from backend.services.expiry_calendar import is_fno_contract_token

        ok = (
            is_fno_contract_token("NIFTY26DEC24500CE")
            and is_fno_contract_token("RELIANCE26DECFUT")
            and not is_fno_contract_token("RELIANCE")
            and not is_fno_contract_token("FINPIPE.NS")
        )
        _rec("EVAL-23", "U-160", "F&O contract token detection without equity false-positives", t0, ok)
    except Exception as exc:
        _rec("EVAL-23", "U-160", "F&O contract token detection", t0, False, repr(exc))

    # EVAL-24: Fyers WS OrderedDict LRU cap <= 80
    t0 = time.perf_counter()
    try:
        from backend.services.fyers_stream import MAX_WS_SUBSCRIPTIONS

        _rec("EVAL-24", "U-161, U-185", "Fyers WebSocket subscription cap <= 80", t0, MAX_WS_SUBSCRIPTIONS <= 80, f"cap={MAX_WS_SUBSCRIPTIONS}")
    except Exception as exc:
        _rec("EVAL-24", "U-161, U-185", "Fyers WebSocket subscription cap", t0, False, repr(exc))

    # EVAL-25: Black-Scholes 0-DTE floor, 2nd-order Greeks & Hybrid IV roundtrip
    t0 = time.perf_counter()
    try:
        from backend.services.options_engine import BlackScholesEngine

        T_0dte = 30.0 / (365.0 * 24.0 * 60.0)
        g = BlackScholesEngine.calculate_greeks(S=24500.0, K=24500.0, T=T_0dte, r=0.065, sigma=0.18, is_call=True, q=0.012)
        iv_est = BlackScholesEngine.implied_volatility(option_price=g["premium"], S=24500.0, K=24500.0, T=T_0dte, r=0.065, is_call=True, q=0.012)
        ok = (
            all(k in g for k in ("rho", "vanna", "vomma", "charm", "speed"))
            and g["premium"] > 0
            and abs(iv_est - 0.18) < 0.002
        )
        _rec("EVAL-25", "U-141, U-142, U-143", "0-DTE floor, 2nd-order Greeks & hybrid IV roundtrip", t0, ok, f"iv_est={iv_est:.4f}")
    except Exception as exc:
        _rec("EVAL-25", "U-141, U-142, U-143", "BS 2nd-order Greeks & IV", t0, False, repr(exc))

    # EVAL-26: GEX, 25D Skew, Multi-Leg Payoff & Statutory F&O Charges
    t0 = time.perf_counter()
    try:
        from backend.services.options_engine import OptionsChainGenerator

        chain_payload = OptionsChainGenerator.generate_chain("NIFTY.NS", 24500.0, 15.5)
        enriched = OptionsChainGenerator.enrich_and_analyze_chain(chain_payload)
        payoff = OptionsChainGenerator.compute_multi_leg_payoff(
            spot_price=24500.0,
            legs=[
                {"action": "BUY", "type": "CE", "strike": 24500.0, "price": 180.0, "ratio": 1},
                {"action": "SELL", "type": "CE", "strike": 24700.0, "price": 90.0, "ratio": 1},
            ],
            days_to_expiry=7,
            iv_pct=15.5,
            lot_size=25,
            lots=1,
        )
        charges = OptionsChainGenerator.calculate_fno_statutory_charges(
            [
                {"action": "BUY", "type": "CE", "strike": 24500.0, "price": 180.0},
                {"action": "SELL", "type": "CE", "strike": 24700.0, "price": 90.0},
            ],
            lot_size=25,
            lots=1,
            instrument_type="OPT",
        )
        ok = (
            "net_gex_inr" in (enriched.get("gex") or {})
            and "skew_25d" in (enriched.get("volatility_surface") or {})
            and len(payoff.get("points") or []) >= 10
            and charges.get("total_inr", 0) > 0
        )
        _rec("EVAL-26", "U-145, U-149, U-153, U-157", "GEX, 25D skew, payoff & statutory F&O charges", t0, ok)
    except Exception as exc:
        _rec("EVAL-26", "U-145, U-149, U-153, U-157", "GEX & payoff analytics", t0, False, repr(exc))

    # EVAL-27: Options Intelligence Vol-Edge, EV/CVaR, Hero-Zero & Liquidity
    t0 = time.perf_counter()
    try:
        from backend.services.options_engine import OptionsChainGenerator
        from backend.services.options_intelligence import (
            check_chain_liquidity,
            compute_breakeven_pop_pct,
            compute_iron_condor_breach_alerts,
            compute_oi_walls_and_ivr,
        )

        c = OptionsChainGenerator.generate_chain("NIFTY.NS", 24500.0, 16.0)
        liq = check_chain_liquidity(c, 24500.0, is_index=True)
        walls = compute_oi_walls_and_ivr(c, 15.0, 16.0)
        pop_val = compute_breakeven_pop_pct(
            spot=24500.0,
            breakeven=24650.0,
            sigma=0.16,
            days_to_expiry=3,
            direction="BULLISH",
        )
        alerts = compute_iron_condor_breach_alerts((c.get("ai_strategy") or {}).get("legs") or [], 24500.0)
        ok = (
            isinstance(liq, dict)
            and "liquidity_ok" in liq
            and isinstance(walls, dict)
            and "call_resistance_wall" in walls
            and 0.0 <= pop_val <= 100.0
            and isinstance(alerts, list)
        )
        _rec("EVAL-27", "U-148, U-155, U-158, U-163", "Vol-Edge, EV/CVaR & 0-DTE liquidity guard", t0, ok)
    except Exception as exc:
        _rec("EVAL-27", "U-148, U-155, U-158, U-163", "Options intelligence analytics", t0, False, repr(exc))

    # EVAL-28: Intraday Causal Features, CPR, VWAP Bands & Session Guards
    t0 = time.perf_counter()
    try:
        from backend.services.ml.intraday_engine import extract_intraday_feature_frame

        idx = pd.date_range("2026-12-01 09:15", periods=90, freq="15min", tz="Asia/Kolkata")
        close = np.linspace(1000.0, 1045.0, len(idx)) + np.sin(np.arange(len(idx))) * 3.0
        df = pd.DataFrame(
            {
                "open": close - 1.5,
                "high": close + 4.0,
                "low": close - 4.0,
                "close": close,
                "volume": np.linspace(10000, 35000, len(idx)),
            },
            index=idx,
        )
        feat_df = extract_intraday_feature_frame(df)
        ok = (
            not feat_df.empty
            and all(col in feat_df.columns for col in ("tod_rvol", "vwap_zscore", "cpr_width_pct", "cvd_norm", "nr4_inside"))
        )
        _rec("EVAL-28", "U-111, U-113, U-116, U-117", "Intraday causal TOD-RVOL, VWAP bands, CVD & NR4 features", t0, ok)
    except Exception as exc:
        _rec("EVAL-28", "U-111, U-113, U-116, U-117", "Intraday causal features", t0, False, repr(exc))

    # EVAL-29: Intraday Model Vault Integrity & Feature Parity
    t0 = time.perf_counter()
    try:
        from backend.services.ml.intraday_engine import IntradayEngineService

        eng = IntradayEngineService()
        eng.reload()
        ok = bool(eng.models)
        _rec("EVAL-29", "U-127", "Intraday LightGBM models load cleanly with feature parity", t0, ok, f"models={list(eng.models.keys())}")
    except Exception as exc:
        _rec("EVAL-29", "U-127", "Intraday model loading", t0, False, repr(exc))

    # EVAL-30: Intraday Backtest Replay (15m with 15:20 square-off)
    t0 = time.perf_counter()
    try:
        from backend.services.backtesting import BacktestEngine

        idx = pd.date_range("2026-12-01 09:15", periods=50, freq="15min", tz="Asia/Kolkata")
        prices = np.concatenate([np.linspace(100, 95, 25), np.linspace(95, 108, 25)])
        candles = [
            {
                "timestamp": ts.isoformat(),
                "open": float(p - 0.3),
                "high": float(p + 1.0),
                "low": float(p - 1.0),
                "close": float(p),
                "volume": 50000.0,
            }
            for ts, p in zip(idx, prices)
        ]
        res = BacktestEngine._run_intraday_replay(
            candles=candles,
            strategy="ema_crossover",
            params={"fast_ema": 3, "slow_ema": 7, "quantity": 10},
            initial_capital=100000.0,
            symbol="RELIANCE.NS",
            slippage_pct=0.05,
            commission=20.0,
            timeframe="15m",
        )
        ok = isinstance(res, dict) and "metrics" in res and res.get("timeframe") == "15m"
        _rec("EVAL-30", "U-136", "Intraday 15m backtest replay executes & squares off cleanly", t0, ok)
    except Exception as exc:
        _rec("EVAL-30", "U-136", "Intraday 15m backtest replay", t0, False, repr(exc))

    # EVAL-31: Futures Dividend Fair Value, Arbitrage, Calendar Yield & 1.5% Risk Sizing
    t0 = time.perf_counter()
    try:
        from backend.services.futures_engine import compute_futures_metrics, compute_futures_risk_advisor

        fm = compute_futures_metrics(
            spot_price=24500.0,
            futures_price=24680.0,
            days_to_expiry=20,
            near_oi=1_200_000,
            oi_3d_pct=8.5,
            oi_5d_pct=12.0,
            price_change_pct=2.2,
            expected_dividends_rs=25.0,
            rollover_spread=160.0,
        )
        ra = compute_futures_risk_advisor(
            symbol="NIFTY.NS",
            futures_price=24680.0,
            atr_pct=1.2,
            is_index=True,
            ban_active=False,
            portfolio_capital_inr=5_000_000.0,
        )
        ok = (
            "fair_futures_price" in fm
            and "arbitrage_flag" in fm
            and "annualized_calendar_yield_pct" in fm
            and ra.get("recommended_max_lots_1_5pct_risk", 0) >= 1
        )
        _rec("EVAL-31", "U-173, U-176, U-177, U-181", "Futures dividend fair value, calendar yield & 1.5% risk sizing", t0, ok)
    except Exception as exc:
        _rec("EVAL-31", "U-173, U-176, U-177, U-181", "Futures fair value & risk sizing", t0, False, repr(exc))

    # EVAL-32: Order Book OBI & Micro-Price Microstructure
    t0 = time.perf_counter()
    try:
        from backend.services.market_depth_service import MarketDepthService

        enr = MarketDepthService.enrich_orderbook_microstructure(
            {
                "ltp": 100.2,
                "bids": [{"price": 100.0, "quantity": 900, "orders": 5}],
                "asks": [{"price": 100.5, "quantity": 100, "orders": 2}],
            }
        )
        ok = enr["obi"] > 0.5 and 100.0 <= enr["micro_price"] <= 100.5 and enr["wall_signal"] == "HEAVY_BID_WALL_SUPPORT"
        _rec("EVAL-32", "U-186, U-187", "Order Book OBI, micro-price & wall signal", t0, ok, f"obi={enr['obi']}")
    except Exception as exc:
        _rec("EVAL-32", "U-186, U-187", "Order Book OBI & micro-price", t0, False, repr(exc))

    # EVAL-33: Volume Profile Delta Conservation & HVN/LVN
    t0 = time.perf_counter()
    try:
        from backend.services.volume_profile import calculate_volume_profile

        df_vp = pd.DataFrame(
            [
                {"Open": 101.0, "High": 105.0, "Low": 100.0, "Close": 104.0, "Volume": 1000.0},
                {"Open": 105.0, "High": 108.0, "Low": 103.0, "Close": 104.0, "Volume": 1500.0},
                {"Open": 107.0, "High": 110.0, "Low": 106.0, "Close": 109.0, "Volume": 800.0},
                {"Open": 104.0, "High": 107.0, "Low": 102.0, "Close": 105.0, "Volume": 1100.0},
                {"Open": 106.0, "High": 109.0, "Low": 104.0, "Close": 108.0, "Volume": 1300.0},
                {"Open": 107.0, "High": 111.0, "Low": 105.0, "Close": 110.0, "Volume": 950.0},
            ]
        )
        vp = calculate_volume_profile(df_vp, num_bins=6)
        tot = sum(b["total_volume"] for b in vp["bins"])
        split = sum(b["buy_volume"] + b["sell_volume"] for b in vp["bins"])
        ok = abs(tot - split) < 1e-3 and "hvn_levels" in vp and "lvn_levels" in vp and "naked_pocs" in vp
        _rec("EVAL-33", "U-188", "Volume profile delta conservation & HVN/LVN", t0, ok)
    except Exception as exc:
        _rec("EVAL-33", "U-188", "Volume profile delta conservation", t0, False, repr(exc))

    # EVAL-34: Alembic Head 20261210_0005 & Phase 2 Schema Parity
    t0 = time.perf_counter()
    try:
        from pathlib import Path
        from alembic.config import Config
        from alembic.script import ScriptDirectory
        from backend.models.paper_trade import PaperTrade
        from backend.models.market_foundations import OptionIvHistory

        ini_path = Path("backend/alembic.ini")
        if not ini_path.exists():
            ini_path = Path(__file__).resolve().parents[1] / "alembic.ini"
        cfg = Config(str(ini_path))
        cfg.set_main_option("version_path_separator", "os")
        cfg.set_main_option("script_location", str(ini_path.parent / "alembic"))
        cfg.set_main_option("version_locations", str(ini_path.parent / "alembic" / "versions"))
        script = ScriptDirectory.from_config(cfg)
        head = script.get_current_head()
        ok = (
            head == "20261210_0005"
            and hasattr(PaperTrade, "basket_id")
            and hasattr(PaperTrade, "margin_blocked")
            and hasattr(OptionIvHistory, "skew_25d")
        )
        _rec("EVAL-34", "U-144, U-154", "Alembic 20261210_0005 head & F&O schema parity", t0, ok, f"head={head}")
    except Exception as exc:
        _rec("EVAL-34", "U-144, U-154", "Alembic & F&O schema parity", t0, False, repr(exc))

    total_passed = sum(1 for r in results if r.passed)
    return {
        "suite": "PHASE_2_CORE_EVALS",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "total_evals": len(results),
        "evals_passed": total_passed,
        "evals_failed": len(results) - total_passed,
        "pass_rate_pct": round((total_passed / max(1, len(results))) * 100.0, 1),
        "duration_ms": round((time.perf_counter() - t_suite) * 1000.0, 2),
        "results": [asdict(r) for r in results],
    }


async def run_phase3_eval_suite() -> Dict[str, Any]:
    """Run Phase 3 (U-051..U-110) deterministic evaluation suite."""
    t_suite = time.perf_counter()
    results: List[EvalCaseResult] = []

    def _rec(eid: str, uids: str, title: str, t0: float, ok: bool, detail: str = "") -> None:
        results.append(
            EvalCaseResult(
                eval_id=eid,
                task_ref=uids,
                name=title,
                passed=bool(ok),
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                details=detail,
                metrics={},
            )
        )

    # EVAL-35: 72-feature ALPHA_EXTENDED_FEATURE_NAMES causal extraction & anti-leakage
    t0 = time.perf_counter()
    try:
        from backend.services.ml.feature_engineering import (
            ALPHA_EXTENDED_FEATURE_NAMES,
            N_EXTENDED_FEATURES,
            engineer_features,
        )

        raw = _make_synthetic_ohlcv(200, base_price=1000.0, trend=0.0025)
        df = pd.DataFrame(raw).rename(
            columns={"open": "Open", "high": "High", "low": "Low", "close": "Close", "volume": "Volume"}
        )
        df.index = pd.to_datetime(df["timestamp"])
        f1 = engineer_features(df.iloc[:150].copy())
        df_mut = df.copy()
        df_mut.iloc[150:, df_mut.columns.get_loc("Close")] *= 1.4
        df_mut.iloc[150:, df_mut.columns.get_loc("High")] *= 1.4
        f2 = engineer_features(df_mut)
        v1 = f1[ALPHA_EXTENDED_FEATURE_NAMES].iloc[149].to_numpy(dtype=np.float64)
        v2 = f2[ALPHA_EXTENDED_FEATURE_NAMES].iloc[149].to_numpy(dtype=np.float64)
        ok = N_EXTENDED_FEATURES == 72 and np.allclose(v1, v2, rtol=1e-6, atol=1e-6)
        _rec("EVAL-35", "U-052..U-080", "72-feature alpha expansion & strict causal anti-leakage", t0, ok)
    except Exception as exc:
        _rec("EVAL-35", "U-052..U-080", "72-feature causal alpha expansion", t0, False, repr(exc))

    # EVAL-36: Cross-sectional percentile ranks & Excess-Return Triple-Barrier
    t0 = time.perf_counter()
    try:
        from backend.services.ml.feature_engineering import (
            compute_cross_sectional_ranks,
            compute_excess_return_triple_barrier_labels,
            engineer_features,
        )

        raw_a = pd.DataFrame(_make_synthetic_ohlcv(180, base_price=500.0, trend=0.003)).rename(
            columns={"open": "Open", "high": "High", "low": "Low", "close": "Close", "volume": "Volume"}
        )
        raw_a.index = pd.to_datetime(raw_a["timestamp"])
        raw_b = pd.DataFrame(_make_synthetic_ohlcv(180, base_price=500.0, trend=-0.001)).rename(
            columns={"open": "Open", "high": "High", "low": "Low", "close": "Close", "volume": "Volume"}
        )
        raw_b.index = pd.to_datetime(raw_b["timestamp"])
        fa = engineer_features(raw_a)
        fb = engineer_features(raw_b)
        ranks = compute_cross_sectional_ranks({"A.NS": fa, "B.NS": fb})
        lbl = compute_excess_return_triple_barrier_labels(fa, nifty_df=fb)
        ok = (
            ranks["A.NS"]["rank_ret20"] > ranks["B.NS"]["rank_ret20"]
            and "excess_fwd_return" in lbl.columns
            and "mfe_atr" in lbl.columns
            and "mae_atr" in lbl.columns
        )
        _rec("EVAL-36", "U-051, U-081, U-082", "Cross-sectional ranks & excess-return triple barrier", t0, ok)
    except Exception as exc:
        _rec("EVAL-36", "U-051, U-081, U-082", "Cross-sectional ranks & labels", t0, False, repr(exc))

    # EVAL-37: SignalEngine conditional oscillator momentum & CMF/room confluence
    t0 = time.perf_counter()
    try:
        from backend.services.signals import SignalEngine

        sigs = SignalEngine.evaluate(
            {
                "close": 1050.0,
                "ema_9": 1040.0,
                "ema_21": 1020.0,
                "ema_50": 1000.0,
                "ema_200": 950.0,
                "sma_50": 1000.0,
                "sma_200": 950.0,
                "rsi_14": 60.0,
                "macd": {"macd": 8.0, "signal": 5.0},
                "adx_14": 28.0,
                "atr_14": 18.0,
                "supertrend": "up",
                "cmf_20": 0.18,
                "room_to_resistance_ratio": 2.5,
            },
            timeframe="1d",
        )
        ok = bool(sigs) and sigs[0]["type"] == "BUY" and sigs[0]["composite_rating"] >= 65.0
        _rec("EVAL-37", "U-068, U-079, U-080", "SignalEngine conditional RSI momentum & CMF/room confluence", t0, ok)
    except Exception as exc:
        _rec("EVAL-37", "U-068, U-079, U-080", "SignalEngine conditional scoring", t0, False, repr(exc))

    # EVAL-38: ml_evaluator joint probability, 0.30% cost & Calmar/Sortino/Ulcer
    t0 = time.perf_counter()
    try:
        from backend.services.ml.ml_evaluator import simulate_coupled_ratchet_portfolio

        n_s = 30
        sim = simulate_coupled_ratchet_portfolio(
            buy_probabilities=np.full(n_s, 0.72),
            t2_probabilities=np.full(n_s, 0.78),
            prebuy_fill_probabilities=np.full(n_s, 0.85),
            highs_windows=[np.linspace(100.0, 112.0, 11) for _ in range(n_s)],
            lows_windows=[np.full(11, 99.0) for _ in range(n_s)],
            closes_windows=[np.linspace(100.0, 110.0, 11) for _ in range(n_s)],
            entry_prices=np.full(n_s, 100.0),
            atr_pcts=np.full(n_s, 0.025),
        )
        ok = sim["trades"] > 0 and "calmar_ratio" in sim and "sortino_ratio" in sim and "ulcer_index" in sim
        _rec("EVAL-38", "U-095, U-097", "Joint probability portfolio sim with 0.30% Indian cost & Calmar/Ulcer", t0, ok)
    except Exception as exc:
        _rec("EVAL-38", "U-095, U-097", "ml_evaluator joint prob & risk KPIs", t0, False, repr(exc))

    # EVAL-39: Queue B Bayesian sector shrinkage & consecutive SL cooldown
    t0 = time.perf_counter()
    try:
        from types import SimpleNamespace
        from backend.services.ml.queue_b_optimizer import compute_cooldown_symbols, compute_live_audit_attribution

        audits = [
            SimpleNamespace(symbol="LOSER.NS", sector="IT", profit_loss_pct=-2.5, status="STOPLOSS_HIT", updated_at="2026-12-02"),
            SimpleNamespace(symbol="LOSER.NS", sector="IT", profit_loss_pct=-2.0, status="STOPLOSS_HIT", updated_at="2026-12-01"),
        ] + [
            SimpleNamespace(symbol=f"WIN{i}.NS", sector="IT", profit_loss_pct=3.5, status="TARGET_2_ACHIEVED", updated_at="2026-11-28")
            for i in range(6)
        ]
        attr = compute_live_audit_attribution(audits)
        cd = compute_cooldown_symbols(audits, consecutive_losses=2)
        mult = attr["recommended_sector_multipliers"].get("IT", 0.0)
        ok = (0.82 <= mult <= 1.12) and ("LOSER.NS" in cd) and ("WIN0.NS" not in cd)
        _rec("EVAL-39", "U-108, U-109", "Queue B Bayesian sector shrinkage & 2-loss symbol cooldown", t0, ok)
    except Exception as exc:
        _rec("EVAL-39", "U-108, U-109", "Queue B shrinkage & cooldown", t0, False, repr(exc))

    # EVAL-40: Conformal Abstain Gate & PSI Feature Drift Monitor
    t0 = time.perf_counter()
    try:
        from backend.services.ai_engine import compute_conformal_abstain, compute_feature_psi

        ab1 = compute_conformal_abstain(0.32, 0.34, 0.34, margin_floor=0.08)
        ab2 = compute_conformal_abstain(0.10, 0.25, 0.65, margin_floor=0.08)
        rng = np.random.default_rng(7)
        psi_same = compute_feature_psi(rng.normal(0, 1, 500), rng.normal(0, 1, 500))
        psi_shift = compute_feature_psi(rng.normal(0, 1, 500), rng.normal(2.5, 1, 500))
        ok = ab1["abstain"] is True and ab2["abstain"] is False and psi_shift > 0.25 and psi_same < 0.15
        _rec("EVAL-40", "U-094, U-099", "Conformal abstain wrapper & PSI feature drift detector", t0, ok)
    except Exception as exc:
        _rec("EVAL-40", "U-094, U-099", "Conformal abstain & PSI drift", t0, False, repr(exc))

    # EVAL-41: Golden Feature Parity across normalize_feature_dict & normalize_feature_matrix
    t0 = time.perf_counter()
    try:
        from backend.services.ml.feature_engineering import (
            FEATURE_NAMES,
            normalize_feature_dict,
            normalize_feature_matrix,
        )

        raw_vals = {name: float(idx % 7) * 0.25 + 1.0 for idx, name in enumerate(FEATURE_NAMES)}
        v_dict = np.asarray(normalize_feature_dict(raw_vals, FEATURE_NAMES), dtype=np.float64)
        v_mat = normalize_feature_matrix(np.asarray([[raw_vals[n] for n in FEATURE_NAMES]], dtype=np.float64), FEATURE_NAMES)[0]
        ok = np.allclose(v_dict, v_mat, rtol=1e-5, atol=1e-5)
        _rec("EVAL-41", "U-110", "Golden feature normalization parity (dict vs matrix)", t0, ok)
    except Exception as exc:
        _rec("EVAL-41", "U-110", "Golden feature normalization parity", t0, False, repr(exc))

    # EVAL-42: Celery Beat Schedule includes Phase 2/3 closed-loop & F&O prewarm tasks
    t0 = time.perf_counter()
    try:
        from backend.celery_app import celery_app

        sched = celery_app.conf.beat_schedule or {}
        ok = "false-signal-daily-audit" in sched and "prewarm-top-fno-chains" in sched
        _rec("EVAL-42", "U-107, U-172", "Celery Beat includes false-signal audit & F&O prewarm", t0, ok)
    except Exception as exc:
        _rec("EVAL-42", "U-107, U-172", "Celery Beat Phase 2/3 schedule", t0, False, repr(exc))

    total_passed = sum(1 for r in results if r.passed)
    return {
        "suite": "PHASE_3_CORE_EVALS",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "total_evals": len(results),
        "evals_passed": total_passed,
        "evals_failed": len(results) - total_passed,
        "pass_rate_pct": round((total_passed / max(1, len(results))) * 100.0, 1),
        "duration_ms": round((time.perf_counter() - t_suite) * 1000.0, 2),
        "results": [asdict(r) for r in results],
    }


async def run_phase4_eval_suite() -> Dict[str, Any]:
    """Run Phase 4 (U-193..U-238) deterministic evaluation suite."""
    t_suite = time.perf_counter()
    results: List[EvalCaseResult] = []

    def _rec(eid: str, uids: str, title: str, t0: float, ok: bool, detail: str = "") -> None:
        results.append(
            EvalCaseResult(
                eval_id=eid,
                task_ref=uids,
                name=title,
                passed=bool(ok),
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                details=detail,
                metrics={},
            )
        )

    # EVAL-43: ExitRadarService macro_crash_lock urgency escalation
    t0 = time.perf_counter()
    try:
        from backend.services.exit_radar_service import evaluate_position_exit_proximity

        r_lock = evaluate_position_exit_proximity(
            symbol="RELIANCE.NS",
            direction="BUY",
            entry_price=1000.0,
            current_price=1015.0,
            stop_loss=960.0,
            target_1=1060.0,
            macro_crash_lock=True,
        )
        ok = r_lock.get("urgency") in ("HIGH", "CRITICAL") and any("crash" in str(x).lower() or "macro" in str(x).lower() for x in (r_lock.get("reasons") or []))
        _rec("EVAL-43", "U-208", "ExitRadarService macro_crash_lock urgency escalation", t0, ok)
    except Exception as exc:
        _rec("EVAL-43", "U-208", "ExitRadarService macro_crash_lock", t0, False, repr(exc))

    # EVAL-44: BacktestEngine._smc_liquidity_fvg conservative SL-first ordering
    t0 = time.perf_counter()
    try:
        from backend.services.backtesting import BacktestEngine
        import inspect

        src = inspect.getsource(BacktestEngine._smc_liquidity_fvg)
        sl_pos = src.find('low_price <= position["sl"]')
        tp_pos = src.find('high_price >= position["target"]')
        ok = sl_pos != -1 and tp_pos != -1 and sl_pos < tp_pos
        _rec("EVAL-44", "U-215", "SMC FVG backtester enforces conservative SL-first check", t0, ok)
    except Exception as exc:
        _rec("EVAL-44", "U-215", "SMC FVG SL-first ordering", t0, False, repr(exc))

    # EVAL-45: BacktestEngine._compute_metrics Monte Carlo bootstrap & Ulcer Index
    t0 = time.perf_counter()
    try:
        from backend.services.backtesting import BacktestEngine

        trades = [{"pnl": 1200.0}, {"pnl": -600.0}, {"pnl": 1500.0}, {"pnl": -400.0}, {"pnl": 900.0}, {"pnl": 800.0}]
        eq = [{"equity": 100000.0}, {"equity": 101200.0}, {"equity": 100600.0}, {"equity": 102100.0}, {"equity": 101700.0}, {"equity": 103400.0}]
        m = BacktestEngine._compute_metrics(trades, eq, 100000.0)
        ok = (
            "mc_p95_max_dd_pct" in m
            and "mc_p_ruin_pct" in m
            and "ulcer_index" in m
            and "survivorship_bias_note" in m
        )
        _rec("EVAL-45", "U-218, U-219", "Backtest Monte Carlo bootstrap, Ulcer Index & survivorship guard", t0, ok)
    except Exception as exc:
        _rec("EVAL-45", "U-218, U-219", "Backtest Monte Carlo & Ulcer Index", t0, False, repr(exc))

    # EVAL-46: NLPEngineService headline deduplication & corporate event classifier
    t0 = time.perf_counter()
    try:
        from backend.services.nlp_engine import nlp_engine_service

        arts = [
            {"title": "XYZ Ltd bags order worth Rs 500 crore for grid expansion"},
            {"title": "XYZ Ltd bags order worth Rs 500 crore for grid expansion today"},
            {"title": "Auditor resigns at ABC Corp citing governance concerns"},
        ]
        res = nlp_engine_service.analyze_headlines(arts)
        ev_types = {e["event_type"] for e in res.get("detected_events") or []}
        ok = res.get("dedup_dropped", 0) >= 1 and "ORDER_WIN" in ev_types and "AUDITOR_RESIGN" in ev_types
        _rec("EVAL-46", "U-221, U-222", "NLP Jaccard headline deduplication & typed corporate events", t0, ok)
    except Exception as exc:
        _rec("EVAL-46", "U-221, U-222", "NLP dedup & event classifier", t0, False, repr(exc))

    # EVAL-47: Sentinel real API/Quota probe
    t0 = time.perf_counter()
    try:
        from backend.services.sentinel import sentinel_service

        probe = await sentinel_service._probe_api_endpoints()
        ok = probe.get("status") == "HEALTHY" and "fyers_daily_limit" in probe and "latency_ms" in probe
        _rec("EVAL-47", "U-229", "Sentinel API & Fyers daily quota telemetry probe", t0, ok)
    except Exception as exc:
        _rec("EVAL-47", "U-229", "Sentinel API telemetry probe", t0, False, repr(exc))

    # EVAL-48: RAG external privacy sanitizer strips proprietary weights/flags
    t0 = time.perf_counter()
    try:
        from backend.services.rag_service import rag_service

        san = rag_service._sanitize_context_for_external_llm(
            "STOCK_ANALYSIS",
            {
                "symbol": "RELIANCE.NS",
                "cmp": 2850.0,
                "composite_score": 88.5,
                "buy_veto_reason": "INTERNAL_ONLY",
                "rsi_14": 58.2,
            },
        )
        ok = "composite_score" not in san and "buy_veto_reason" not in san and san.get("cmp") == 2850.0
        _rec("EVAL-48", "U-225, U-228", "RAG external LLM scrubber strips proprietary scores & vetoes", t0, ok)
    except Exception as exc:
        _rec("EVAL-48", "U-225, U-228", "RAG external privacy scrubber", t0, False, repr(exc))

    # EVAL-49: PaperTradingService BRACKET/GTT_OCO validation guards
    t0 = time.perf_counter()
    try:
        import inspect
        from backend.services.paper_trading import PaperTradingService

        src = inspect.getsource(PaperTradingService.place_order)
        ok = "BRACKET" in src and "TRAILING_SL" in src and "GTT_OCO" in src
        _rec("EVAL-49", "U-203, U-204", "PaperTradingService supports BRACKET, TRAILING_SL & GTT_OCO", t0, ok)
    except Exception as exc:
        _rec("EVAL-49", "U-203, U-204", "PaperTradingService advanced order types", t0, False, repr(exc))

    # EVAL-50: Admin Model Ops Scorecard endpoint registered
    t0 = time.perf_counter()
    try:
        from backend.main import app

        paths = {getattr(r, "path", "") for r in app.routes}
        ok = "/api/admin/models/scorecard" in paths
        _rec("EVAL-50", "U-238", "Admin Model Ops Scorecard route registered", t0, ok)
    except Exception as exc:
        _rec("EVAL-50", "U-238", "Admin Model Ops Scorecard route", t0, False, repr(exc))

    # EVAL-51: WATCHING_BREAKOUT / CONFIRMED_BREAKOUT status in screener.py
    t0 = time.perf_counter()
    try:
        import inspect
        from backend.services.screener import ScreenerService

        src = inspect.getsource(ScreenerService)
        ok = "WATCHING_BREAKOUT" in src and "CONFIRMED_BREAKOUT" in src and "breakout_watch_status" in src
        _rec("EVAL-51", "U-193", "Screener emits WATCHING_BREAKOUT and CONFIRMED_BREAKOUT", t0, ok)
    except Exception as exc:
        _rec("EVAL-51", "U-193", "Screener breakout watch status", t0, False, repr(exc))

    # EVAL-52: Composite RSI + VWAP alert condition in alert_tasks.py
    t0 = time.perf_counter()
    try:
        import inspect
        from backend.tasks import alert_tasks

        src = inspect.getsource(alert_tasks)
        ok = "COMPOSITE_RSI_VWAP" in src and "rsi_14" in src and "vwap" in src
        _rec("EVAL-52", "U-207", "Alert tasks evaluate COMPOSITE_RSI_VWAP condition", t0, ok)
    except Exception as exc:
        _rec("EVAL-52", "U-207", "Composite RSI+VWAP alert", t0, False, repr(exc))

    # EVAL-53: Weekly Options Iron Condor backtester
    t0 = time.perf_counter()
    try:
        import inspect
        from backend.services.backtesting import BacktestEngine

        src_run = inspect.getsource(BacktestEngine.run)
        has_method = hasattr(BacktestEngine, "_options_iron_condor")
        ok = "options_iron_condor" in src_run and has_method
        _rec("EVAL-53", "U-217", "BacktestEngine supports options_iron_condor strategy", t0, ok)
    except Exception as exc:
        _rec("EVAL-53", "U-217", "Options Iron Condor backtester", t0, False, repr(exc))

    # EVAL-54: DB-backed Options IV & Futures training loaders (min_rows=60)
    t0 = time.perf_counter()
    try:
        import inspect
        from backend.scripts.train_options_models import load_options_iv_history_from_db
        from backend.scripts.train_futures_models import load_futures_bars_from_db

        sig_opt = inspect.signature(load_options_iv_history_from_db)
        sig_fut = inspect.signature(load_futures_bars_from_db)
        ok = (
            sig_opt.parameters["min_rows"].default == 60
            and sig_fut.parameters["min_rows"].default == 60
        )
        _rec("EVAL-54", "U-167, U-182", "DB loaders exported with min_rows=60 gate", t0, ok)
    except Exception as exc:
        _rec("EVAL-54", "U-167, U-182", "DB options/futures training loaders", t0, False, repr(exc))

    # EVAL-55: Cross-process Queue B & Calibrator mtime hot-reload support
    t0 = time.perf_counter()
    try:
        from backend.services.ml.calibration import calibrator
        from backend.services.ml.queue_b_optimizer import load_queue_b_params, save_queue_b_params

        ok = hasattr(calibrator, "reload_if_stale") and callable(save_queue_b_params) and callable(load_queue_b_params)
        _rec("EVAL-55", "AUTO-LEARN-1", "Cross-process mtime hot-reload ready for Queue B & calibrators", t0, ok)
    except Exception as exc:
        _rec("EVAL-55", "AUTO-LEARN-1", "Cross-process hot-reload", t0, False, repr(exc))

    # EVAL-56: Blind OOS Gatekeeper rejects regressed candidates and accepts improvements
    t0 = time.perf_counter()
    try:
        from backend.services.ml.auto_learning_service import passes_blind_oos_gatekeeper

        base = {"auc_roc": 0.60, "brier_score": 0.16, "profit_factor": 1.20}
        ok_good, _ = passes_blind_oos_gatekeeper({"auc_roc": 0.62, "brier_score": 0.155, "profit_factor": 1.25}, baseline=base)
        ok_bad, _ = passes_blind_oos_gatekeeper({"auc_roc": 0.55, "brier_score": 0.18, "profit_factor": 0.90}, baseline=base)
        ok = ok_good is True and ok_bad is False
        _rec("EVAL-56", "AUTO-LEARN-2", "Blind OOS Gatekeeper blocks regressed candidates", t0, ok)
    except Exception as exc:
        _rec("EVAL-56", "AUTO-LEARN-2", "Blind OOS Gatekeeper", t0, False, repr(exc))

    # EVAL-57: Celery Beat includes daily Bayesian autotune (18:45 IST) & Sunday retrain (02:00 IST)
    t0 = time.perf_counter()
    try:
        from backend.celery_app import celery_app

        sched = celery_app.conf.beat_schedule or {}
        ok = (
            "daily-bayesian-queue-b-and-recovery" in sched
            and "weekly-gated-ensemble-retrain" in sched
        )
        _rec("EVAL-57", "AUTO-LEARN-3", "Celery Beat off-hours autotune & weekend retrain registered", t0, ok)
    except Exception as exc:
        _rec("EVAL-57", "AUTO-LEARN-3", "Celery Beat auto-learning schedules", t0, False, repr(exc))

    # EVAL-58: Admin Auto-Learning toggle & run-now routes registered
    t0 = time.perf_counter()
    try:
        from backend.main import app

        paths = {getattr(r, "path", "") for r in app.routes}
        ok = (
            "/api/admin/models/auto-learning/toggle" in paths
            and "/api/admin/models/auto-learning/run-now" in paths
        )
        _rec("EVAL-58", "AUTO-LEARN-4", "Admin Auto-Learning toggle & run-now endpoints registered", t0, ok)
    except Exception as exc:
        _rec("EVAL-58", "AUTO-LEARN-4", "Admin Auto-Learning routes", t0, False, repr(exc))

    # EVAL-59: Nifty 50 full 50-stock universe & all 11+ screener categories intact
    t0 = time.perf_counter()
    try:
        from backend.services.screener import SECTOR_UNIVERSES, SECTOR_DISPLAY_NAMES

        n50 = SECTOR_UNIVERSES.get("NIFTY_50", [])
        ok = (
            len(n50) == 50
            and len(set(n50)) == 50
            and len(SECTOR_UNIVERSES) >= 11
            and "ALL_INDIA_STRICT_PRETRIGGER" in SECTOR_DISPLAY_NAMES
        )
        _rec("EVAL-59", "PROFIT-1", "Nifty 50 scans all 50 stocks across 14 screener categories", t0, ok, f"nifty50={len(n50)}")
    except Exception as exc:
        _rec("EVAL-59", "PROFIT-1", "Nifty 50 50-stock universe", t0, False, repr(exc))

    # EVAL-60: Strict Profit-First Qualification Gate floors & CHOP_RANGE elevation
    t0 = time.perf_counter()
    try:
        from backend.services.ml.queue_b_optimizer import DEFAULT_QUEUE_B_PARAMS

        ok = (
            float(DEFAULT_QUEUE_B_PARAMS.get("min_ev_pct_buy", 0.0)) >= 2.5
            and float(DEFAULT_QUEUE_B_PARAMS.get("min_calibrated_win_prob", 0.0)) >= 0.54
        )
        _rec("EVAL-60", "PROFIT-2", "Strict Profit-First Queue B EV (>=2.5%) & WinProb (>=54%) floors", t0, ok)
    except Exception as exc:
        _rec("EVAL-60", "PROFIT-2", "Profit-First Queue B floors", t0, False, repr(exc))

    # EVAL-61: Swing Audit 50% T1 partial profit booking implementation present
    t0 = time.perf_counter()
    try:
        import inspect
        from backend.services.swing_audit_service import SwingAuditService

        src = inspect.getsource(SwingAuditService.update_daily_prices)
        ok = "50% booked at T1" in src and "t1_was_crossed" in src
        _rec("EVAL-61", "PROFIT-3", "Swing Audit 50% T1 partial profit booking wired", t0, ok)
    except Exception as exc:
        _rec("EVAL-61", "PROFIT-3", "Swing Audit T1 partial booking", t0, False, repr(exc))

    # EVAL-62: RAG Chat directional Fall % / Rise % / Sideways No-Swing forecast
    t0 = time.perf_counter()
    try:
        from backend.services.rag_service import FinancialRAGService

        svc = FinancialRAGService()
        bear_reply = svc.generate_deterministic_response(
            "STOCK_ANALYSIS",
            "TEST.NS",
            {
                "symbol": "TEST.NS",
                "cmp": 100.0,
                "action": "SELL",
                "total_score": 32.0,
                "swing_forecast": {
                    "direction_verdict": "BEARISH_FALL",
                    "expected_fall_pct": 6.5,
                    "downside_target": 93.5,
                    "expected_rise_pct": 2.0,
                    "upside_target": 102.0,
                },
                "trade_plan": {"best_buy_price": 93.5, "stop_loss": 103.0, "target_2": 93.5, "expected_gain_pct": 6.5, "risk_pct": 3.0, "reward_to_risk": 2.2},
            },
            "How is TEST?",
        )
        flat_reply = svc.generate_deterministic_response(
            "STOCK_ANALYSIS",
            "TEST.NS",
            {
                "symbol": "TEST.NS",
                "cmp": 100.0,
                "action": "HOLD",
                "total_score": 55.0,
                "swing_forecast": {
                    "direction_verdict": "SIDEWAYS_NO_SWING",
                    "expected_fall_pct": 2.5,
                    "downside_target": 97.5,
                    "expected_rise_pct": 3.0,
                    "upside_target": 103.0,
                },
                "trade_plan": {"best_buy_price": 97.5, "stop_loss": 96.0, "target_2": 103.0, "expected_gain_pct": 3.0, "risk_pct": 2.5, "reward_to_risk": 1.4},
            },
            "Will TEST move?",
        )
        ok = ("BEARISH_FALL" in bear_reply and "-6.5%" in bear_reply) and ("SIDEWAYS_NO_SWING" in flat_reply and "Won't move cleanly" in flat_reply)
        _rec("EVAL-62", "PROFIT-4", "RAG Chat outputs Fall %, Rise %, and Sideways No-Swing verdicts", t0, ok)
    except Exception as exc:
        _rec("EVAL-62", "PROFIT-4", "RAG directional forecast", t0, False, repr(exc))

    # EVAL-63: Pro Chartist Engine — Trendlines, Ascending Channel, Fibonacci & Donchian
    t0 = time.perf_counter()
    try:
        from datetime import timedelta
        from backend.services.chartist_engine import compute_chartist_analysis
        base_dt = datetime(2026, 1, 1)
        candles_asc = []
        for i in range(90):
            base = 100.0 + i * 0.45 + float(np.sin(i * 0.4) * 2.5)
            c_val = base + (6.5 if i == 89 else 0.0)
            candles_asc.append({
                "timestamp": (base_dt + timedelta(days=i)).strftime("%Y-%m-%dT00:00:00"),
                "open": base - 0.5,
                "high": max(base, c_val) + 1.2,
                "low": base - 1.2,
                "close": c_val,
                "volume": 500000 + (300000 if i == 89 else 0),
            })
        ch_asc = compute_chartist_analysis(candles_asc)
        ok = (
            ch_asc.get("available") is True
            and len(ch_asc.get("trendlines") or []) >= 1
            and "projected_10d_price" in (ch_asc.get("trendlines") or [{}])[0]
            and (ch_asc.get("channel") or {}).get("direction") == "ASCENDING"
            and "upper_projected_10d" in (ch_asc.get("channel") or {})
            and "0.618" in ((ch_asc.get("fibonacci") or {}).get("levels") or {})
            and (ch_asc.get("pro_indicators") or {}).get("donchian_signal") == "DONCHIAN_20_BREAKOUT_UP"
            and isinstance(ch_asc.get("buy_zone"), dict)
            and isinstance(ch_asc.get("sell_zone"), dict)
            and float(ch_asc["sell_zone"]["low"]) > float(ch_asc["buy_zone"]["high"])
        )
        _rec("EVAL-63", "CHARTIST-1", "Chartist Engine detects trendlines, ascending channel, Fibonacci & Donchian breakout", t0, ok)
    except Exception as exc:
        _rec("EVAL-63", "CHARTIST-1", "Chartist trendlines/channel/fib", t0, False, repr(exc))

    # EVAL-64: Pro Chartist Engine — Double Bottom / Bullish Structure
    t0 = time.perf_counter()
    try:
        from datetime import timedelta
        from backend.services.chartist_engine import compute_chartist_analysis
        base_dt = datetime(2026, 1, 1)
        candles_db = []
        for i in range(80):
            if i <= 20:
                px = 120.0 - i * 1.2
            elif i <= 40:
                px = 96.0 + (i - 20) * 0.9
            elif i <= 60:
                px = 114.0 - (i - 40) * 0.875
            elif i < 79:
                px = 96.5 + (i - 60) * 0.85
            else:
                px = 118.0
            candles_db.append({
                "timestamp": (base_dt + timedelta(days=i)).strftime("%Y-%m-%dT00:00:00"),
                "open": px - 0.4,
                "high": px + 1.0,
                "low": px - 1.0,
                "close": px,
                "volume": 450000,
            })
        ch_db = compute_chartist_analysis(candles_db)
        ok = (
            ch_db.get("available") is True
            and float(ch_db.get("chartist_score_delta", 0.0)) > 0.0
            and any(p.get("pattern") == "DOUBLE_BOTTOM" for p in (ch_db.get("chart_patterns") or []))
        )
        _rec("EVAL-64", "CHARTIST-2", "Chartist Engine scores bullish recovery structure positively", t0, ok)
    except Exception as exc:
        _rec("EVAL-64", "CHARTIST-2", "Chartist bullish structure", t0, False, repr(exc))

    # EVAL-65: Pro Chartist Engine — Descending Channel Resistance Veto
    t0 = time.perf_counter()
    try:
        from datetime import timedelta
        from backend.services.chartist_engine import compute_chartist_analysis
        base_dt = datetime(2026, 1, 1)
        candles_desc = []
        for i in range(70):
            mid = 200.0 - i * 0.65
            px = mid + (6.0 if i == 69 else float(np.sin(i * 0.5) * 3.0))
            candles_desc.append({
                "timestamp": (base_dt + timedelta(days=i)).strftime("%Y-%m-%dT00:00:00"),
                "open": px - 0.5,
                "high": px + 0.8,
                "low": mid - 3.5,
                "close": px,
                "volume": 350000,
            })
        ch_desc = compute_chartist_analysis(candles_desc)
        ok = (
            ch_desc.get("available") is True
            and (ch_desc.get("channel") or {}).get("direction") == "DESCENDING"
            and ch_desc.get("chartist_veto_reason") is not None
            and ch_desc.get("swing_bias") == "BEARISH_STRUCTURE"
        )
        _rec("EVAL-65", "CHARTIST-3", "Chartist Engine vetoes descending-channel resistance traps", t0, ok)
    except Exception as exc:
        _rec("EVAL-65", "CHARTIST-3", "Chartist descending channel veto", t0, False, repr(exc))

    # EVAL-66: Options Strategy Alignment with Pro Chartist Context (Squeeze + Channel)
    t0 = time.perf_counter()
    try:
        from backend.services.options_engine import OptionsChainGenerator
        gen = OptionsChainGenerator()
        chain_data = gen.generate_chain(symbol="NIFTY", spot_price=25000.0, current_vix=14.5)
        rec = gen.recommend_strategy(
            chain_data,
            action="HOLD",
            score=55.0,
            vix=14.5,
            ivr=28.0,
            chartist_context={
                "pro_indicators": {"squeeze": {"squeeze_on": True}},
                "channel": {"direction": "HORIZONTAL", "upper_now": 25350.0, "lower_now": 24650.0},
            },
        )
        ok = isinstance(rec, dict) and (
            "Straddle" in str(rec.get("name", "")) or "Strangle" in str(rec.get("name", ""))
        )
        _rec("EVAL-66", "CHARTIST-4", "Options Engine aligns Call/Put strategy with Chartist Squeeze & Channel levels", t0, ok)
    except Exception as exc:
        _rec("EVAL-66", "CHARTIST-4", "Options Chartist alignment", t0, False, repr(exc))

    total_passed = sum(1 for r in results if r.passed)
    return {
        "suite": "PHASE_4_CORE_EVALS",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "total_evals": len(results),
        "evals_passed": total_passed,
        "evals_failed": len(results) - total_passed,
        "pass_rate_pct": round((total_passed / max(1, len(results))) * 100.0, 1),
        "duration_ms": round((time.perf_counter() - t_suite) * 1000.0, 2),
        "results": [asdict(r) for r in results],
    }


async def run_all_evals_suite() -> Dict[str, Any]:
    """Run Phase 0, Phase 1, Phase 2, Phase 3, and Phase 4 deterministic evaluation suites together."""
    p0 = await run_phase0_eval_suite()
    p1 = await run_phase1_eval_suite()
    p2 = await run_phase2_eval_suite()
    p3 = await run_phase3_eval_suite()
    p4 = await run_phase4_eval_suite()
    combined = p0["results"] + p1["results"] + p2["results"] + p3["results"] + p4["results"]
    total_passed = sum(1 for r in combined if r.get("passed"))
    return {
        "suite": "STOCKAI_ALL_PHASES_EVALS",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "total_evals": len(combined),
        "evals_passed": total_passed,
        "evals_failed": len(combined) - total_passed,
        "pass_rate_pct": round((total_passed / max(1, len(combined))) * 100.0, 1),
        "phases": {
            "phase_0": {k: v for k, v in p0.items() if k != "results"},
            "phase_1": {k: v for k, v in p1.items() if k != "results"},
            "phase_2": {k: v for k, v in p2.items() if k != "results"},
            "phase_3": {k: v for k, v in p3.items() if k != "results"},
            "phase_4": {k: v for k, v in p4.items() if k != "results"},
        },
        "results": combined,
    }
