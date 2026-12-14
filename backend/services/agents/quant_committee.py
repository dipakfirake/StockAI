"""
Deterministic 6-Agent Institutional Quant Committee (`< 5 ms` per stock, ZERO Groq calls).

Six specialized agents inspect every candidate stock sequentially inside ScreenerService
and coordinate on a unified Verdict (entry timing, calibrated T2 probability, Expected Value,
half-Kelly sizing, and hard physics guardrail):
  1. DataHygieneAgent          — Median turnover, circuit locks, MAD volatility & spike gate
  2. MacroRegimeAgent          — Nifty 50 trend, VIX fear proxy, Beta-neutral alpha & choppiness
  3. SmartMoneyStructureAgent  — Volume Profile POC/VAL, 20D VWAP, Pre-Buy Pullback Zone predictor
  4. FundamentalDeliveryAgent  — ROE/ROCE/Growth/Debt quality + Delivery conviction & bull-trap check
  5. QuantMLEnsembleAgent      — Calibrated 48-feat Ensemble + PreBuy Fill + Conditional T2 Win prob
  6. QueueBRiskPortfolioAgent  — Whipsaw-tuned SL/T1/T2 ladder, net EV%, Half-Kelly size & Physics Assert
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import numpy as np

from backend.services.data_integrity import assess_ohlcv_integrity, enforce_trade_plan_invariants
from backend.services.ml.calibration import calibrator
from backend.services.ml.queue_b_optimizer import load_queue_b_params


@dataclass
class AgentOpinion:
    agent: str
    verdict: str  # PASS / CAUTION / VETO / BULLISH / BEARISH
    score: float
    summary: str
    metrics: Dict[str, Any] = field(default_factory=dict)


def _compute_volume_profile_poc_val(candles: List[dict], bins: int = 16) -> tuple[float, float, float]:
    """Compute lightweight 30-bar Volume Profile Point-of-Control (POC), VAL, and VAH via canonical VP engine."""
    tail = candles[-30:] if candles else []
    if len(tail) < 5:
        return 0.0, 0.0, 0.0
    try:
        from backend.services.indicators import candles_to_df
        from backend.services.volume_profile import calculate_volume_profile
        vp = calculate_volume_profile(candles_to_df(tail), num_bins=bins)
        if vp and vp.get("poc"):
            return round(float(vp["poc"]), 2), round(float(vp["val"]), 2), round(float(vp["vah"]), 2)
    except Exception:
        pass
    closes = np.array([float(c.get("close") or 0.0) for c in tail], dtype=np.float64)
    lo, hi = float(np.min(closes)), float(np.max(closes))
    return round((lo + hi) * 0.5, 2), round(lo, 2), round(hi, 2)


def _compute_anchored_vwap_20d(candles: List[dict]) -> float:
    tail = candles[-20:] if candles else []
    if not tail:
        return 0.0
    tps = np.array([((float(c.get("high") or c.get("close") or 0.0) + float(c.get("low") or c.get("close") or 0.0) + float(c.get("close") or 0.0)) / 3.0) for c in tail], dtype=np.float64)
    vols = np.array([max(1.0, float(c.get("volume") or 1.0)) for c in tail], dtype=np.float64)
    denom = float(np.sum(vols))
    return round(float(np.sum(tps * vols) / denom), 2) if denom > 0 else 0.0


class QuantCommittee:
    """Orchestrates all 6 specialist quant agents cleanly in pure Python/NumPy."""

    @staticmethod
    def evaluate(
        *,
        symbol: str,
        candles: List[dict],
        current_price: float,
        indicators: Dict[str, Any],
        ai_res: Dict[str, Any],
        fund_score: float,
        sentiment_score: float,
        tech_raw: float,
        nifty_ind: Optional[Dict[str, Any]] = None,
        delivery_pct: Optional[float] = None,
        avg_turnover_cr: Optional[float] = None,
        cap_segment: str = "SMALL_CAP",
        sector: str = "",
        ml_feature_vector: Optional[np.ndarray] = None,
        require_liquidity_check: bool = False,
        info: Optional[Dict[str, Any]] = None,
        corp_meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        qb = load_queue_b_params()
        opinions: List[AgentOpinion] = []

        # ── Agent 1: DataHygieneAgent ─────────────────────────────────────────
        hygiene = assess_ohlcv_integrity(
            candles,
            symbol=symbol,
            avg_turnover_cr=avg_turnover_cr,
            require_liquidity_check=require_liquidity_check,
        )
        opinions.append(AgentOpinion(
            agent="DataHygieneAgent",
            verdict="PASS" if hygiene.is_tradable else "VETO",
            score=100.0 if hygiene.is_tradable else (45.0 if hygiene.is_valid else 15.0),
            summary=hygiene.veto_reason or "Clean OHLCV, liquidity & volatility profile",
            metrics=hygiene.metrics,
        ))

        # ── Agent 2: MacroRegimeAgent ─────────────────────────────────────────
        n_ind = nifty_ind or {}
        n_ema20 = float(n_ind.get("ema_20") or n_ind.get("ema_21") or 0.0)
        n_ema50 = float(n_ind.get("ema_50") or 0.0)
        n_rsi = float(n_ind.get("rsi") or n_ind.get("rsi_14") or 50.0)
        nifty_rs = float(indicators.get("rs_momentum_20d") or 0.0)
        adx_val = float(indicators.get("adx_14") or indicators.get("adx") or 22.0)

        is_nifty_bearish = (n_ema20 > 0 and n_ema50 > 0 and n_ema20 < n_ema50) or (n_rsi < 45.0)
        regime_label = "BEARISH_MARKET_REGIME" if is_nifty_bearish else ("LAGGING_ALPHA" if nifty_rs < -0.04 else "CONSTRUCTIVE_UPTREND")
        regime_score = 48.0 if is_nifty_bearish else (65.0 if nifty_rs < 0 else min(92.0, 72.0 + nifty_rs * 100.0))
        opinions.append(AgentOpinion(
            agent="MacroRegimeAgent",
            verdict="CAUTION" if is_nifty_bearish else "BULLISH",
            score=round(regime_score, 1),
            summary=f"Regime {regime_label}, RS={nifty_rs * 100:+.1f}%, ADX={adx_val:.1f}",
            metrics={"is_nifty_bearish": is_nifty_bearish, "rs_20d": round(nifty_rs, 4), "adx": round(adx_val, 1)},
        ))

        # ── Agent 3: SmartMoneyStructureAgent (Confluence Pre-Buy Locator) ───
        raw_atr = float(indicators.get("atr_14") or 0.0)
        atr = max(raw_atr, current_price * 0.015) if current_price > 0 else 1.0
        atr_safe = min(atr, current_price * 0.06) if current_price > 0 else atr
        ema_21 = float(indicators.get("ema_21") or 0.0)
        ema_50 = float(indicators.get("ema_50") or 0.0)
        poc, val_px, vah_px = _compute_volume_profile_poc_val(candles)
        avwap_20 = _compute_anchored_vwap_20d(candles)

        # Confluence Best Buy Zone blends 21-EMA, Volume Profile POC/VAL, and Anchored VWAP
        support_candidates = [px for px in (ema_21, poc, val_px, avwap_20) if current_price * 0.85 <= px <= current_price * 1.02]
        confluence_support = float(np.median(support_candidates)) if support_candidates else (current_price - 0.45 * atr_safe)
        smart_best_buy = round(max(0.05, min(current_price, confluence_support) if current_price > confluence_support + 0.35 * atr_safe else confluence_support), 2)
        gap_pct = ((current_price - smart_best_buy) / smart_best_buy * 100.0) if smart_best_buy > 0 else 0.0

        if -4.0 <= gap_pct <= 0.3:
            entry_timing_status = "AT_BEST_BUY"
        elif 0.3 < gap_pct <= 4.5:
            entry_timing_status = "PRE_BUY_APPROACHING"
        elif gap_pct > 4.5:
            entry_timing_status = "EXTENDED_WAIT"
        else:
            entry_timing_status = "DEEP_SUPPORT"

        opinions.append(AgentOpinion(
            agent="SmartMoneyStructureAgent",
            verdict="BULLISH" if entry_timing_status in ("AT_BEST_BUY", "PRE_BUY_APPROACHING") else "CAUTION",
            score=84.0 if entry_timing_status == "AT_BEST_BUY" else (76.0 if entry_timing_status == "PRE_BUY_APPROACHING" else 58.0),
            summary=f"{entry_timing_status}: BestBuy ₹{smart_best_buy:.2f} (POC ₹{poc:.2f}, VWAP ₹{avwap_20:.2f}, gap {gap_pct:+.1f}%)",
            metrics={
                "confluence_best_buy": smart_best_buy,
                "poc": poc,
                "val": val_px,
                "vah": vah_px,
                "avwap_20": avwap_20,
                "entry_timing_status": entry_timing_status,
                "gap_pct": round(gap_pct, 2),
            },
        ))

        # ── Agent 4: FundamentalDeliveryAgent ─────────────────────────────────
        deliv_val = float(delivery_pct) if delivery_pct is not None else None
        deliv_adj = 0.0
        deliv_note = "Standard volume structure"
        if deliv_val is not None:
            if deliv_val >= 52.0:
                deliv_adj = 6.0
                deliv_note = f"Strong institutional delivery ({deliv_val:.0f}%)"
            elif deliv_val < 22.0 and current_price > ema_21 > 0:
                deliv_adj = -7.0
                deliv_note = f"Low-delivery rally warning ({deliv_val:.0f}%)"
            else:
                deliv_note = f"Healthy delivery ({deliv_val:.0f}%)"
        opinions.append(AgentOpinion(
            agent="FundamentalDeliveryAgent",
            verdict="PASS" if (fund_score + deliv_adj) >= 55.0 else "CAUTION",
            score=round(max(0.0, min(100.0, fund_score + deliv_adj)), 1),
            summary=f"Fund={fund_score:.0f}/100 | {deliv_note}",
            metrics={"delivery_pct": deliv_val, "delivery_adjustment": deliv_adj},
        ))

        # ── Agent 5: QuantMLEnsembleAgent (PreBuy + Conditional T2 Probability) ──
        probs = (ai_res or {}).get("probabilities") or {}
        p_buy = float(probs.get("buy", 0.33) or 0.33)
        p_sell = float(probs.get("sell", 0.33) or 0.33)
        ml_conf = float((ai_res or {}).get("confidence", 0.5) or 0.5)
        uncertainty = (ai_res or {}).get("uncertainty") or {}
        disagreement = float(uncertainty.get("model_disagreement", 0.0) or 0.0)
        is_uncertain = bool(uncertainty.get("is_high_uncertainty", False)) or (disagreement >= 0.24)

        fill_prob_model: Optional[float] = None
        t2_prob_model: Optional[float] = None
        if ml_feature_vector is not None and len(ml_feature_vector) >= 48:
            fill_prob_model, t2_prob_model = calibrator.predict_prebuy_and_t2(ml_feature_vector)

        # Graceful continuous fallback when specialized HistGB artifacts are absent/mocked
        if fill_prob_model is None:
            if gap_pct <= 0.2:
                fill_prob_model = 0.88
            else:
                # Pullback likelihood decays smoothly with gap / ATR
                z_gap = gap_pct / max(1.2, (atr_safe / max(current_price, 1e-6)) * 100.0 * 1.4)
                fill_prob_model = float(np.clip(math.exp(-0.45 * (z_gap ** 1.35)), 0.15, 0.90))

        if t2_prob_model is None:
            # Synthesize bounded calibrated win probability from ensemble + trend alignment
            base_prob = 0.42 + (p_buy * 0.28) + ((tech_raw - 50.0) / 250.0) + ((fund_score - 50.0) / 350.0)
            if is_nifty_bearish:
                base_prob -= 0.06
            t2_prob_model = float(np.clip(base_prob, 0.20, 0.78))

        p_buy_dir = p_buy / max(1e-6, p_buy + p_sell)
        dir_cal = p_buy_dir
        if "directional_buy" in getattr(calibrator, "head_calibrators", {}):
            dir_cal = float(calibrator.calibrate_head("directional_buy", p_buy_dir))

        # Anchor calibrated win probability on Conditional T2-Given-BestBuy (t2_prob_model) + directional margin,
        # preventing flat 3-class priors (0.26/0.49/0.25) from either inflating coin flips or choking strong T2 setups.
        ml_margin = p_buy - p_sell
        if ml_margin < 0.0:
            base_win = float(np.clip(0.32 + (ml_margin * 0.60) + ((float(t2_prob_model) - 0.50) * 0.30), 0.28, 0.48))
        else:
            t2_anchor = float(t2_prob_model)
            dir_anchor = 0.55 * p_buy + 0.45 * dir_cal if p_buy >= 0.35 else (0.50 + ml_margin * 0.65)
            base_win = float(np.clip(0.60 * t2_anchor + 0.40 * dir_anchor, 0.32, 0.72))

        t2_delta = float(np.clip((float(t2_prob_model) - 0.50) * 0.25, -0.05, 0.05))
        tech_delta = float(np.clip((tech_raw - 58.0) / 400.0, -0.05, 0.06))
        rs_delta = float(np.clip(nifty_rs, -0.10, 0.12) * 0.25)
        adx_delta = float(np.clip((adx_val - 20.0) / 220.0, -0.02, 0.03))
        regime_penalty = -0.04 if is_nifty_bearish else 0.0

        calibrated_win_prob = round(
            float(np.clip(base_win + t2_delta + tech_delta + rs_delta + adx_delta + regime_penalty, 0.28, 0.76)),
            4,
        )
        opinions.append(AgentOpinion(
            agent="QuantMLEnsembleAgent",
            verdict="VETO" if is_uncertain else ("BULLISH" if calibrated_win_prob >= 0.54 and p_sell < 0.45 else "CAUTION"),
            score=round(calibrated_win_prob * 100.0, 1),
            summary=f"Calibrated T2 Win={calibrated_win_prob * 100:.0f}%, PreBuy Fill={fill_prob_model * 100:.0f}%, Disagreement={disagreement:.2f}",
            metrics={
                "calibrated_win_prob": calibrated_win_prob,
                "best_buy_reach_prob": round(float(fill_prob_model), 4),
                "t2_hit_prob_at_best_buy": round(float(t2_prob_model), 4),
                "model_disagreement": round(disagreement, 4),
                "is_high_uncertainty": is_uncertain,
            },
        ))

        # ── Agent 6: QueueBRiskPortfolioAgent (Expectancy & Sizing Multiplier) ─
        sec_mults = qb.get("sector_multipliers") or {}
        sec_mult = float(sec_mults.get(sector, 1.0))

        # Scale calibrated win prob around 2:1 R:R breakeven (0.35 -> 50/100 score, 0.55 -> 79/100)
        ml_edge_score = float(np.clip(50.0 + (calibrated_win_prob - 0.35) * 145.0, 15.0, 98.0))
        institutional_score = (
            (tech_raw * 0.25)
            + (ml_edge_score * 0.30)
            + (min(100.0, fund_score + deliv_adj) * 0.25)
            + (sentiment_score * 0.20)
        ) * sec_mult
        inst_score_clamped = round(max(0.0, min(100.0, institutional_score)), 2)

        opinions.append(AgentOpinion(
            agent="QueueBRiskPortfolioAgent",
            verdict="PASS" if inst_score_clamped >= 70.0 and hygiene.is_tradable else "CAUTION",
            score=inst_score_clamped,
            summary=f"Composite={inst_score_clamped:.1f} | SL={qb['sl_atr_mult']:.2f}xATR, T1={qb['t1_ratchet_fraction']:.2f}T2, SecMult={sec_mult:.2f}",
            metrics={"sector_multiplier": sec_mult, "ml_edge_score": round(ml_edge_score, 1)},
        ))

        from backend.services.agents.advisory_panel import AdvisoryPanel

        professional_advisory = AdvisoryPanel.evaluate(
            info=info,
            candles=candles,
            current_price=current_price,
            indicators=indicators or {},
            hygiene_tradable=hygiene.is_tradable,
            hygiene_veto=hygiene.veto_reason,
            hygiene_metrics=hygiene.metrics,
            cap_segment=cap_segment,
            macro_regime=regime_label,
            delivery_pct=deliv_val,
            corp_meta=corp_meta,
        )

        base_min_ev = max(2.5, float(qb.get("min_ev_pct_buy", 2.5)))
        base_min_win = max(0.54, float(qb.get("min_calibrated_win_prob", 0.54)))
        if regime_label in ("CHOP_RANGE", "HIGH_VOL_EXPANSION", "BEAR_DISTRIBUTION", "BEARISH_MARKET_REGIME"):
            base_min_ev = max(base_min_ev, 3.2)
            base_min_win = max(base_min_win, 0.58)

        return {
            "hygiene": hygiene,
            "regime_label": regime_label,
            "is_nifty_bearish": is_nifty_bearish,
            "poc": poc,
            "avwap_20": avwap_20,
            "confluence_best_buy": smart_best_buy,
            "entry_timing_status": entry_timing_status,
            "best_buy_reach_prob": round(float(fill_prob_model), 4),
            "t2_hit_prob_at_best_buy": round(float(t2_prob_model), 4),
            "calibrated_win_prob": calibrated_win_prob,
            "model_disagreement": round(disagreement, 4),
            "is_high_uncertainty": is_uncertain,
            "delivery_adjustment": deliv_adj,
            "institutional_score": inst_score_clamped,
            "sl_atr_mult": float(qb["sl_atr_mult_largecap"] if cap_segment == "LARGE_CAP" else qb["sl_atr_mult"]),
            "t1_ratchet_fraction": float(qb.get("t1_ratchet_fraction", 0.55)),
            "min_ev_pct_buy": base_min_ev,
            "min_calibrated_win_prob": base_min_win,
            "cost_pct": float(qb.get("round_trip_cost_pct", 0.20)),
            "agent_opinions": [
                {"agent": op.agent, "verdict": op.verdict, "score": op.score, "summary": op.summary}
                for op in opinions
            ],
            "professional_advisory": professional_advisory,
        }

    @staticmethod
    def finalize_risk_and_expectancy(
        *,
        trade_plan: Dict[str, Any],
        action: str,
        cap_segment: str,
        calibrated_win_prob: float,
        best_buy_reach_prob: float,
        cost_pct: float = 0.20,
    ) -> Dict[str, Any]:
        """
        Compute net Expected Value (EV%), Half-Kelly volatility-parity position size,
        and run the final Hard Trade-Plan Physics Assert.
        """
        gain_pct = float(trade_plan.get("expected_gain_pct") or 0.0)
        risk_pct = float(trade_plan.get("risk_pct") or 0.0)
        p = float(np.clip(calibrated_win_prob, 0.15, 0.85))
        ev_pct = round((p * gain_pct) - ((1.0 - p) * risk_pct) - cost_pct, 2)

        # Half-Kelly Position Sizing bounded cleanly [3.0%, 12.0%]
        b = (gain_pct / risk_pct) if risk_pct > 0 else 2.0
        kelly_full = ((b * p) - (1.0 - p)) / max(b, 0.5)
        vol_parity_cap = 8.0 / max(risk_pct, 2.0)  # Normalize ~2% risk per portfolio trade
        half_kelly = max(0.0, 0.5 * kelly_full * 100.0)
        pos_size_pct = round(float(np.clip(min(half_kelly if half_kelly > 0 else 4.0, vol_parity_cap * 3.0), 3.0, 12.0)), 1)

        physics_ok, physics_err = enforce_trade_plan_invariants(trade_plan, action, cap_segment=cap_segment)
        return {
            "expected_value_pct": ev_pct,
            "position_size_pct": pos_size_pct,
            "best_buy_reach_prob": round(best_buy_reach_prob, 4),
            "physics_ok": physics_ok,
            "physics_err": physics_err,
        }
