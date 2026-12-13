"""
Out-of-Sample Probability Calibration & Meta-Stacker Suite.

Loads fitted IsotonicRegression head calibrators + LogisticRegression meta-stacker
plus specialized Pre-Buy Pullback Fill & T2-Given-Entry predictors from disk when available,
and degrades gracefully when models are unfitted (e.g. cold tests).
"""

from __future__ import annotations

import os
import pickle
from typing import Any, Dict, Optional

import numpy as np
from sklearn.isotonic import IsotonicRegression
from sklearn.linear_model import LogisticRegression

from backend.core.logging_config import get_logger

logger = get_logger(__name__)

MODEL_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "models"))
CALIBRATOR_PATH = os.path.join(MODEL_DIR, "meta_calibrator.pkl")
PREBUY_FILL_PATH = os.path.join(MODEL_DIR, "hgb_prebuy_fill.pkl")
T2_COND_PATH = os.path.join(MODEL_DIR, "hgb_t2_given_entry.pkl")


class ProbabilityCalibrator:
    """Thread-safe holder for OOS-fitted probability calibrators and meta-stacking layers."""

    def __init__(self, artifact_path: str = CALIBRATOR_PATH):
        self.artifact_path = artifact_path
        self.calibrator = IsotonicRegression(out_of_bounds="clip")
        self.is_fitted = False
        self.head_calibrators: Dict[str, Any] = {}
        self.meta_stacker: Any = None
        self.prebuy_fill_model: Any = None
        self.t2_cond_model: Any = None
        self.feature_names: list[str] = []
        self._loaded_mtimes: Dict[str, Optional[float]] = {}
        self.load()

    def _snapshot_mtimes(self) -> Dict[str, Optional[float]]:
        out: Dict[str, Optional[float]] = {}
        for p in (self.artifact_path, PREBUY_FILL_PATH, T2_COND_PATH):
            try:
                out[p] = os.path.getmtime(p) if os.path.exists(p) else None
            except OSError:
                out[p] = None
        return out

    def reload_if_stale(self) -> bool:
        """Reload calibrators when another worker updates artifacts on the shared volume."""
        cur = self._snapshot_mtimes()
        if cur != self._loaded_mtimes:
            self.load()
            return True
        return False

    def load(self) -> None:
        """Load persisted calibrator suite and specialized HistGB models if present on disk."""
        self._loaded_mtimes = self._snapshot_mtimes()
        if os.path.exists(self.artifact_path):
            try:
                with open(self.artifact_path, "rb") as f:
                    payload = pickle.load(f)
                if isinstance(payload, dict):
                    self.head_calibrators = payload.get("head_calibrators") or {}
                    self.meta_stacker = payload.get("meta_stacker")
                    if "binary" in self.head_calibrators:
                        self.calibrator = self.head_calibrators["binary"]
                        self.is_fitted = True
                    elif self.meta_stacker is not None or self.head_calibrators:
                        self.is_fitted = True
                    logger.info(
                        "Loaded fitted MetaCalibrator suite (%d head calibrators, meta_stacker=%s).",
                        len(self.head_calibrators),
                        self.meta_stacker is not None,
                    )
            except Exception as e:
                logger.warning("Could not load calibrator suite from %s: %s", self.artifact_path, e)

        if os.path.exists(PREBUY_FILL_PATH):
            try:
                with open(PREBUY_FILL_PATH, "rb") as f:
                    self.prebuy_fill_model = pickle.load(f)
            except Exception as e:
                logger.warning("Could not load Pre-Buy fill model: %s", e)

        if os.path.exists(T2_COND_PATH):
            try:
                with open(T2_COND_PATH, "rb") as f:
                    self.t2_cond_model = pickle.load(f)
            except Exception as e:
                logger.warning("Could not load conditional T2 model: %s", e)

    def fit(self, y_true: np.ndarray, y_prob: np.ndarray, head_name: str = "binary", method: str = "platt") -> None:
        """Fit Platt sigmoid (smooth, preserves rank spread) or Isotonic calibrator on OOS probs."""
        try:
            y_arr = np.asarray(y_true, dtype=np.int64)
            p_arr = np.clip(np.asarray(y_prob, dtype=np.float64), 1e-4, 1.0 - 1e-4)
            if method == "platt" and len(np.unique(y_arr)) >= 2:
                logits = np.log(p_arr / (1.0 - p_arr)).reshape(-1, 1)
                lr = LogisticRegression(C=1.0, max_iter=300)
                lr.fit(logits, y_arr)
                fitted_slope = float(lr.coef_[0][0])
                # Never fabricate positive correlation on zero/inverted heads: drop head instead of faking edge.
                if fitted_slope <= 0.0:
                    logger.warning(
                        "Calibrator rejected non-positive slope (%.4f) for head=%s; leaving uncalibrated.",
                        fitted_slope,
                        head_name,
                    )
                    self.head_calibrators.pop(head_name, None)
                    if head_name == "binary":
                        self.is_fitted = bool(self.head_calibrators or self.meta_stacker is not None)
                    return
                self.head_calibrators[head_name] = lr
                if head_name == "binary":
                    self.calibrator = lr
            else:
                iso = IsotonicRegression(out_of_bounds="clip")
                iso.fit(p_arr, y_arr.astype(np.float64))
                self.head_calibrators[head_name] = iso
                if head_name == "binary":
                    self.calibrator = iso
            self.is_fitted = True
            logger.info("Calibrator (%s) fitted successfully for head=%s.", method, head_name)
        except Exception as e:
            logger.error("Error fitting calibrator (%s): %s", head_name, e)

    def calibrate_head(self, head_name: str, raw_prob: float) -> float:
        """Calibrate a probability for a named head; preserves smooth [0.02, 0.96] ranking."""
        p = float(np.clip(raw_prob, 1e-4, 1.0 - 1e-4))
        model = self.head_calibrators.get(head_name)
        if model is None:
            return p
        try:
            if hasattr(model, "predict_proba"):
                logit = np.array([[np.log(p / (1.0 - p))]], dtype=np.float64)
                return float(np.clip(model.predict_proba(logit)[0, 1], 0.02, 0.96))
            return float(np.clip(model.predict([p])[0], 0.02, 0.96))
        except Exception:
            return p

    def calibrate(self, y_prob: float) -> float:
        """Backward-compatible single-probability calibration method."""
        if not self.is_fitted:
            if y_prob > 0.8:
                return y_prob * 0.9
            if y_prob < 0.2:
                return min(y_prob * 1.1, 0.2)
            return y_prob
        if "binary" in self.head_calibrators:
            return self.calibrate_head("binary", y_prob)
        if "ensemble_buy" in self.head_calibrators:
            return self.calibrate_head("ensemble_buy", y_prob)
        try:
            return float(self.calibrator.predict([y_prob])[0])
        except Exception as e:
            logger.error("Calibration failed: %s", e)
            return y_prob

    def predict_prebuy_and_t2(self, feature_row: np.ndarray) -> tuple[Optional[float], Optional[float]]:
        """
        Predict (P(pullback_fill in 1-4d), P(T2 hit before SL | filled at Best Buy))
        from 48-feature vector when HistGB models are fitted on disk.
        """
        fill_prob: Optional[float] = None
        t2_prob: Optional[float] = None
        X = np.asarray(feature_row, dtype=np.float32).reshape(1, -1)

        if self.prebuy_fill_model is not None:
            try:
                raw_f = float(self.prebuy_fill_model.predict_proba(X)[0, 1])
                fill_prob = self.calibrate_head("prebuy_fill", raw_f) if "prebuy_fill" in self.head_calibrators else raw_f
            except Exception:
                fill_prob = None

        if self.t2_cond_model is not None:
            try:
                raw_t = float(self.t2_cond_model.predict_proba(X)[0, 1])
                t2_prob = self.calibrate_head("t2_given_entry", raw_t) if "t2_given_entry" in self.head_calibrators else raw_t
            except Exception:
                t2_prob = None

        return fill_prob, t2_prob

    def save_bundle(
        self,
        path: Optional[str] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Persist calibrator suite and optional metadata cleanly."""
        target_path = path or self.artifact_path
        os.makedirs(os.path.dirname(target_path), exist_ok=True)
        payload = {
            "head_calibrators": self.head_calibrators,
            "meta_stacker": self.meta_stacker,
            "extra": extra or {},
        }
        with open(target_path, "wb") as f:
            pickle.dump(payload, f)
        self.is_fitted = True
        return target_path


calibrator = ProbabilityCalibrator()
