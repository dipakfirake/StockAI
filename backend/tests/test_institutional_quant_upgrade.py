"""
Regression & Integration Suite for StockAI Institutional Quant Upgrade:
  - DataIntegrityGate (median liquidity, circuit lock, MAD outlier, physics assert)
  - Causal 48-Feature Matrix (zero future/bfill leakage)
  - Path-Dependent Triple Barrier & Two-Stage Pre-Buy Limit Labels
  - 6-Agent Deterministic Quant Committee & Queue B Expectancy/Portfolio Optimization
"""

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from backend.services.agents.quant_committee import QuantCommittee
from backend.services.data_integrity import (
    assess_ohlcv_integrity,
    enforce_trade_plan_invariants,
    winsorize_outlier_bars,
)
from backend.services.ml.ensemble import compute_uncertainty_metrics, ensemble_predictor
from backend.services.ml.feature_engineering import (
    FEATURE_NAMES,
    N_FEATURES,
    compute_pre_buy_limit_labels,
    compute_triple_barrier_path_labels,
    engineer_features,
)
from backend.services.ml.ml_evaluator import simulate_coupled_ratchet_portfolio
from backend.services.ml.queue_b_optimizer import compute_live_audit_attribution


def _make_clean_bars(n: int = 80, base: float = 150.0, slope: float = 0.25):
    dt0 = datetime(2026, 8, 1, 10, 0, tzinfo=timezone.utc)
    bars = []
    for i in range(n):
        c = base + i * slope + np.sin(i * 0.35) * 1.8
        bars.append({
            "timestamp": (dt0 + timedelta(days=i)).isoformat(),
            "open": round(c - 0.8, 2),
            "high": round(c + 2.4, 2),
            "low": round(c - 2.1, 2),
            "close": round(c, 2),
            "volume": 280_000 + (i % 5) * 20_000,
        })
    return bars


def test_data_integrity_rejects_circuit_locks_and_pump_illiquidity():
    # 1. Circuit-locked operator stock (High == Low == Close on 10 of 20 sessions)
    circ = _make_clean_bars(30)
    for i in range(15, 25):
        p = 80.0 + (i - 15) * 4.0
        circ[i]["open"] = p
        circ[i]["high"] = p
        circ[i]["low"] = p
        circ[i]["close"] = p
    rep_circ = assess_ohlcv_integrity(circ, symbol="OPERATOR.BO", avg_turnover_cr=4.0, require_liquidity_check=True)
    assert rep_circ.is_tradable is False
    assert "Circuit-locked" in (rep_circ.veto_reason or "")

    # 2. 1-day pump illusion (avg_turnover looks ok on 1 spike, median < 0.2 Cr, dead days)
    pump = _make_clean_bars(25, base=50.0, slope=0.05)
    for i in range(5, 25):
        pump[i]["volume"] = 0 if i % 3 == 0 else 12_000
    pump[-1]["volume"] = 8_000_000  # 1-day pump
    rep_pump = assess_ohlcv_integrity(pump, symbol="PUMP.NS", avg_turnover_cr=3.5, require_liquidity_check=True)
    assert rep_pump.is_tradable is False

    # 3. Hard trade-plan physics invariant firewall
    ok, _ = enforce_trade_plan_invariants(
        {"best_buy_price": 200.0, "stop_loss": 188.0, "target_1": 214.0, "target_2": 226.0, "target_price": 226.0, "target_3": 236.0},
        "BUY",
        cap_segment="SMALL_CAP",
    )
    assert ok is True

    bad_ok, bad_err = enforce_trade_plan_invariants(
        {"best_buy_price": 182.20, "stop_loss": 30.58, "target_1": 348.98, "target_2": 485.44, "target_price": 485.44, "target_3": 1811.27},
        "BUY",
        cap_segment="SMALL_CAP",
    )
    assert bad_ok is False
    assert bad_err is not None


def test_winsorize_and_causal_48_features_zero_leakage():
    bars = _make_clean_bars(130, base=200.0, slope=0.3)
    # Inject single-bar fat-finger wick at index 90
    bars[90]["high"] = 500.0
    cleaned = winsorize_outlier_bars(bars)
    assert cleaned[90]["high"] < 260.0

    df_a = pd.DataFrame([
        {"Open": b["open"], "High": b["high"], "Low": b["low"], "Close": b["close"], "Volume": b["volume"]}
        for b in _make_clean_bars(140, base=200.0, slope=0.25)
    ], index=pd.date_range("2026-01-01", periods=140, freq="B", tz="UTC"))

    df_b = df_a.copy()
    # Perturb ONLY future bar index 125
    df_b.iloc[125, df_b.columns.get_loc("Close")] = df_b.iloc[125]["Close"] * 1.18
    df_b.iloc[125, df_b.columns.get_loc("High")] = df_b.iloc[125]["High"] * 1.22

    nifty = pd.DataFrame({"Close": np.linspace(24000, 25500, 140)}, index=df_a.index)
    vix = pd.DataFrame({"Close": np.linspace(13.0, 16.0, 140)}, index=df_a.index)

    feat_a = engineer_features(df_a, nifty_df=nifty, vix_df=vix, delivery_pct=58.0)
    feat_b = engineer_features(df_b, nifty_df=nifty, vix_df=vix, delivery_pct=58.0)

    assert len(FEATURE_NAMES) == 48 and N_FEATURES == 48
    # Causal check: rows strictly before bar 125 must remain bit-for-bit identical (no bfill leakage!)
    np.testing.assert_allclose(
        feat_a[FEATURE_NAMES].iloc[70:125].to_numpy(),
        feat_b[FEATURE_NAMES].iloc[70:125].to_numpy(),
        atol=1e-7,
    )


def test_path_dependent_triple_barrier_and_pre_buy_labels():
    # Construct controlled path: Day 20 Close=100, Day 21 dips to 97 (fills Best Buy ~98), Day 24 surges to 112 (hits T2!)
    dates = pd.date_range("2026-03-01", periods=50, freq="B", tz="UTC")
    closes = np.full(50, 100.0)
    highs = np.full(50, 101.5)
    lows = np.full(50, 98.5)
    opens = np.full(50, 100.0)
    vols = np.full(50, 300_000.0)

    closes[20] = 100.0
    opens[21], lows[21], highs[21], closes[21] = 98.2, 97.6, 99.5, 99.2
    highs[24] = 112.0
    closes[24] = 111.0

    df = pd.DataFrame({"Open": opens, "High": highs, "Low": lows, "Close": closes, "Volume": vols}, index=dates)
    tb = compute_triple_barrier_path_labels(df, horizon=11)
    assert int(tb["target"].iloc[20]) == 2  # Hit PT cleanly before SL

    pb = compute_pre_buy_limit_labels(df, fill_window=4, hold_horizon=11)
    assert float(pb["pullback_fill"].iloc[20]) == 1.0
    assert float(pb["t2_given_best_buy"].iloc[20]) == 1.0

    # Conservative SL-first check on same bar hitting both barriers
    df_sl = df.copy()
    df_sl.iloc[21, df_sl.columns.get_loc("Low")] = 88.0
    df_sl.iloc[21, df_sl.columns.get_loc("High")] = 115.0
    tb_sl = compute_triple_barrier_path_labels(df_sl, horizon=11)
    assert int(tb_sl["target"].iloc[20]) != 2


def test_quant_committee_pre_buy_and_uncertainty_and_queue_b():
    bars = _make_clean_bars(65, base=100.0, slope=0.4)
    cmp_px = float(bars[-1]["close"])  # Approaching Best Buy ~ 3.6% above canonical VP/AVWAP/EMA confluence median
    indicators = {
        "atr_14": 3.0,
        "ema_21": cmp_px - 2.6,
        "ema_9": cmp_px - 1.0,
        "ema_50": cmp_px - 5.5,
        "adx_14": 27.0,
        "rs_momentum_20d": 0.04,
    }

    # Conflicting ensemble votes -> must flag high uncertainty
    unc = compute_uncertainty_metrics(
        np.array([0.05, 0.15, 0.80]),
        np.array([0.75, 0.15, 0.10]),
        np.array([0.10, 0.70, 0.20]),
        np.array([0.30, 0.33, 0.37]),
    )
    assert unc["is_high_uncertainty"] is True

    # Consensus 3-class votes with normal HOLD mass (~0.50) must NOT falsely trigger disagreement veto
    unc_ok = compute_uncertainty_metrics(
        np.array([0.18, 0.50, 0.32]),
        np.array([0.20, 0.46, 0.34]),
        np.array([0.19, 0.49, 0.32]),
        np.array([0.19, 0.48, 0.33]),
    )
    assert unc_ok["is_high_uncertainty"] is False

    comm = QuantCommittee.evaluate(
        symbol="QUALITY.NS",
        candles=bars,
        current_price=cmp_px,
        indicators=indicators,
        ai_res={"probabilities": {"buy": 0.68, "hold": 0.22, "sell": 0.10}, "confidence": 0.74, "uncertainty": {"model_disagreement": 0.05, "is_high_uncertainty": False}},
        fund_score=82.0,
        sentiment_score=65.0,
        tech_raw=78.0,
        delivery_pct=56.0,
        avg_turnover_cr=14.0,
        cap_segment="SMALL_CAP",
        sector="IT & Technology",
    )
    assert comm["entry_timing_status"] in ("PRE_BUY_APPROACHING", "AT_BEST_BUY")
    assert len(comm["agent_opinions"]) == 6

    comm_weak = QuantCommittee.evaluate(
        symbol="WEAK.NS",
        candles=bars,
        current_price=cmp_px,
        indicators={**indicators, "adx_14": 14.0, "rs_momentum_20d": -0.06},
        ai_res={"probabilities": {"buy": 0.20, "hold": 0.50, "sell": 0.30}, "confidence": 0.52, "uncertainty": {"model_disagreement": 0.04, "is_high_uncertainty": False}},
        fund_score=55.0,
        sentiment_score=48.0,
        tech_raw=28.0,
        cap_segment="LARGE_CAP",
        sector="Metals & Mining",
    )
    assert comm["calibrated_win_prob"] > comm_weak["calibrated_win_prob"] + 0.10

    fin = QuantCommittee.finalize_risk_and_expectancy(
        trade_plan={"best_buy_price": 124.0, "stop_loss": 119.0, "target_1": 129.5, "target_2": 134.5, "target_price": 134.5, "target_3": 140.0, "expected_gain_pct": 8.47, "risk_pct": 4.03},
        action="BUY",
        cap_segment="SMALL_CAP",
        calibrated_win_prob=comm["calibrated_win_prob"],
        best_buy_reach_prob=comm["best_buy_reach_prob"],
    )
    assert fin["physics_ok"] is True
    assert fin["expected_value_pct"] > 0.0
    assert 3.0 <= fin["position_size_pct"] <= 12.0

    # Portfolio simulator verifies coupled ratchet win when T1 hit before reversal
    sim = simulate_coupled_ratchet_portfolio(
        buy_probabilities=np.array([0.65]),
        t2_probabilities=np.array([0.66]),
        highs_windows=[np.array([103.0, 105.0, 104.0, 101.0, 100.2])],
        lows_windows=[np.array([99.0, 101.5, 99.5, 99.8, 99.6])],
        closes_windows=[np.array([102.0, 104.2, 101.0, 100.3, 100.0])],
        entry_prices=np.array([100.0]),
        atr_pcts=np.array([0.025]),
        prob_threshold=0.55,
    )
    assert sim["trades"] == 1
    assert sim["expectancy_pct"] > 0.0  # Breakeven ratchet protected against full SL

    # Queue B attribution summary handles corporate-action excluded exits cleanly
    attr = compute_live_audit_attribution([
        SimpleNamespace(sector="Banking", actual_return_pct=7.2, status="TARGET_ACHIEVED", notes=""),
        SimpleNamespace(sector="IT", actual_return_pct=-49.0, status="STOPLOSS_HIT", notes="[CA_ADJ:BONUS 0.5]"),
    ])
    assert attr["sectors"]["Banking"]["win_rate_pct"] == 100.0
