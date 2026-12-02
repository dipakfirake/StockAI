"""
Ensemble Meta-Learner & Uncertainty Estimator: LightGBM + BiLSTM + Temporal Transformer.

Combines available base model probabilities [sell, hold, buy] using either:
  1. Out-of-sample Logistic Meta-Stacker + Isotonic head calibrators (when fitted), or
  2. Normalized reliability-weighted average (graceful fallback).

Also computes inter-model disagreement (std of P(BUY)) and Shannon entropy
so conflicting predictions are transparently flagged instead of overconfident.
"""

from __future__ import annotations

import logging
from typing import Dict, Optional

import numpy as np

from backend.services.ml.calibration import calibrator

logger = logging.getLogger(__name__)

ENSEMBLE_WEIGHTS = {
    "lgb": 0.34,
    "lstm": 0.34,
    "transformer": 0.32,
}


def compute_uncertainty_metrics(
    lgb_probs: np.ndarray | None,
    lstm_probs: np.ndarray | None,
    transformer_probs: np.ndarray | None,
    combined_probs: np.ndarray,
) -> Dict[str, float | bool]:
    """Quantify disagreement across models and Shannon prediction entropy."""
    buy_votes = []
    sell_votes = []
    for arr in (lgb_probs, lstm_probs, transformer_probs):
        if arr is not None and len(arr) == 3:
            sell_votes.append(float(arr[0]))
            buy_votes.append(float(arr[2]))

    disagreement = float(np.std(buy_votes)) if len(buy_votes) >= 2 else 0.0
    sell_disagreement = float(np.std(sell_votes)) if len(sell_votes) >= 2 else 0.0
    max_disagreement = max(disagreement, sell_disagreement)

    p = np.clip(np.asarray(combined_probs, dtype=np.float64), 1e-6, 1.0)
    p = p / p.sum()
    entropy_norm = float(-np.sum(p * np.log(p)) / np.log(3.0))

    return {
        "model_disagreement": round(max_disagreement, 4),
        "entropy": round(entropy_norm, 4),
        "is_high_uncertainty": bool(max_disagreement >= 0.22 or entropy_norm >= 0.992),
        "active_models": len(buy_votes),
    }


class EnsemblePredictor:
    """Combines LightGBM, LSTM, and Transformer predictions into calibrated [sell, hold, buy]."""

    def predict(
        self,
        lgb_probs: np.ndarray | None,
        lstm_probs: np.ndarray | None,
        transformer_probs: np.ndarray | None,
        vix_norm: float = 0.0,
    ) -> np.ndarray:
        """Combine sub-model probability vectors cleanly."""
        available = {}
        if lgb_probs is not None and len(lgb_probs) == 3:
            available["lgb"] = np.array(lgb_probs, dtype=np.float64)
        if lstm_probs is not None and len(lstm_probs) == 3:
            available["lstm"] = np.array(lstm_probs, dtype=np.float64)
        if transformer_probs is not None and len(transformer_probs) == 3:
            available["transformer"] = np.array(transformer_probs, dtype=np.float64)

        if not available:
            return np.array([1 / 3, 1 / 3, 1 / 3], dtype=np.float32)

        if len(available) == 1:
            single = list(available.values())[0].astype(np.float64)
            return (single / (single.sum() + 1e-8)).astype(np.float32)

        weights = {k: ENSEMBLE_WEIGHTS.get(k, 0.33) for k in available}
        total_weight = sum(weights.values())
        weighted_probs = np.zeros(3, dtype=np.float64)
        for k, probs in available.items():
            weighted_probs += (weights[k] / total_weight) * probs
        weighted_probs = weighted_probs / (weighted_probs.sum() + 1e-8)

        # Blend OOS Logistic Meta-Stacker with weighted ensemble to preserve directional monotonicity
        if calibrator.meta_stacker is not None and len(available) == 3:
            try:
                lgb_v = available["lgb"]
                lstm_v = available["lstm"]
                tfm_v = available["transformer"]
                dis = float(np.std([lgb_v[2], lstm_v[2], tfm_v[2]]))
                meta_x = np.array([[
                    lgb_v[0], lgb_v[1], lgb_v[2],
                    lstm_v[0], lstm_v[1], lstm_v[2],
                    tfm_v[0], tfm_v[1], tfm_v[2],
                    dis, float(vix_norm),
                ]], dtype=np.float64)
                stacked = calibrator.meta_stacker.predict_proba(meta_x)[0]
                if len(stacked) == 3:
                    p_sell_s = calibrator.calibrate_head("ensemble_sell", float(stacked[0])) if "ensemble_sell" in calibrator.head_calibrators else float(stacked[0])
                    p_buy_s = calibrator.calibrate_head("ensemble_buy", float(stacked[2])) if "ensemble_buy" in calibrator.head_calibrators else float(stacked[2])
                    p_hold_s = max(0.02, 1.0 - min(0.96, p_sell_s + p_buy_s))
                    stacked_norm = np.array([p_sell_s, p_hold_s, p_buy_s], dtype=np.float64)
                    stacked_norm = stacked_norm / (stacked_norm.sum() + 1e-8)
                    blended = 0.75 * weighted_probs + 0.25 * stacked_norm
                    blended = blended / (blended.sum() + 1e-8)
                    return blended.astype(np.float32)
            except Exception as e:
                logger.debug("Meta-stacker bypassed, falling back to weighted blend: %s", e)

        return weighted_probs.astype(np.float32)

    def decode(self, probs: np.ndarray, threshold: float = 0.58, min_directional_prob: float = 0.20) -> tuple[str, float]:
        """Convert 3-class [sell, hold, buy] into direction label and directional conviction."""
        p_sell = float(probs[0])
        p_hold = float(probs[1])
        p_buy = float(probs[2])

        if p_buy > p_hold and p_buy > p_sell:
            return "BUY", p_buy
        if p_sell > p_hold and p_sell > p_buy:
            return "SELL", p_sell

        denom = p_buy + p_sell + 1e-8
        directional_buy = p_buy / denom
        directional_sell = p_sell / denom

        if directional_buy >= threshold and p_buy >= min_directional_prob:
            return "BUY", round(directional_buy, 4)
        if directional_sell >= threshold and p_sell >= min_directional_prob:
            return "SELL", round(directional_sell, 4)
        return "HOLD", round(p_hold, 4)

    def format_result(
        self,
        symbol: str,
        probs: np.ndarray,
        model_keys: list[str],
        explanations: list[dict] | None = None,
        uncertainty: Optional[Dict[str, float | bool]] = None,
    ) -> dict:
        """Build the standardised AI score response dict used by ai_engine.py."""
        direction, confidence = self.decode(probs)
        return {
            "symbol": symbol,
            "score": direction,
            "probabilities": {
                "sell": round(float(probs[0]), 4),
                "hold": round(float(probs[1]), 4),
                "buy": round(float(probs[2]), 4),
            },
            "confidence": round(confidence, 4),
            "model": f"ensemble({'_'.join(model_keys)})",
            "models_used": list(model_keys),
            "uncertainty": uncertainty or {"model_disagreement": 0.0, "entropy": 0.5, "is_high_uncertainty": False},
            "explanation": explanations or [],
        }


ensemble_predictor = EnsemblePredictor()
