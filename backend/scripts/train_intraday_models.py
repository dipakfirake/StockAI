"""
Module 3 Offline Trainer: Train Dual-Regime Intraday LightGBM Models:
  - `lgb_intraday_trend.txt` (TREND_BURST regime: ADX >= 20 or RVOL >= 1.45 or ORB break)
  - `lgb_intraday_reversion.txt` (STEADY_REVERSION regime: VWAP / range oscillation)

Uses real cached 60-day 15m data (`28` flagship NSE F&O equities, strictly respecting Fyers/Yahoo limits)
with chronological Fold 1-2 Train -> 2-Day Purge -> Fold 3 Blind OOS evaluation.
"""

from __future__ import annotations

import json
import logging
import os
import pickle
import sys
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from backend.services.ml.intraday_engine import (
    INTRADAY_FEATURES,
    INTRADAY_REVERSION_PATH,
    INTRADAY_TREND_PATH,
    MODEL_DIR,
    extract_intraday_feature_frame,
)
from backend.services.ml.ml_evaluator import evaluate_classification_and_calibration

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("intraday_trainer")

INTRADAY_CACHE = os.path.join(MODEL_DIR, "training_cache", "intraday_60d_28stocks.pkl")
SCRATCH_CACHE = r"C:\Users\dcfir\.gemini\antigravity\brain\a8a07f13-e0af-4240-b377-cfb646b358cd\scratch\intraday_60d_28stocks.pkl"
REPORT_PATH = os.path.join(MODEL_DIR, "intraday_report.json")


def _compute_same_day_path_label(feat_df: pd.DataFrame, i: int) -> int | None:
    """
    Strictly non-lookahead same-day EOD-bounded intraday barrier label:
    1 if +1.4*ATR reached before -1.0*ATR within today's remaining bars, else 0.
    """
    cur_d = feat_df["date_ist"].iloc[i]
    entry = float(feat_df["close"].iloc[i])
    atr = max(float(feat_df["atr14"].iloc[i]), entry * 0.0025)
    tp = entry + 1.4 * atr
    sl = entry - 1.0 * atr

    n = len(feat_df)
    j = i + 1
    while j < n and feat_df["date_ist"].iloc[j] == cur_d:
        lo = float(feat_df["low"].iloc[j])
        hi = float(feat_df["high"].iloc[j])
        if lo <= sl:
            return 0
        if hi >= tp:
            return 1
        j += 1
    if j == i + 1:
        return None
    last_close = float(feat_df["close"].iloc[j - 1])
    return 1 if (last_close - entry) / entry > 0.0015 else 0


def train_intraday_models() -> dict:
    src_path = INTRADAY_CACHE if os.path.exists(INTRADAY_CACHE) else SCRATCH_CACHE
    if not os.path.exists(src_path):
        raise FileNotFoundError("Missing cached 60D 15m intraday dataset.")

    with open(src_path, "rb") as f:
        ds = pickle.load(f)

    # Persist copy cleanly under backend training_cache if needed
    os.makedirs(os.path.dirname(INTRADAY_CACHE), exist_ok=True)
    if src_path != INTRADAY_CACHE:
        with open(INTRADAY_CACHE, "wb") as f:
            pickle.dump(ds, f)

    rows_by_regime = {
        "trend": {"tr_X": [], "tr_y": [], "va_X": [], "va_y": [], "te_X": [], "te_y": []},
        "reversion": {"tr_X": [], "tr_y": [], "va_X": [], "va_y": [], "te_X": [], "te_y": []},
    }

    all_dates = sorted({
        d for sym, val in ds.items() if not sym.startswith("^") and isinstance(val, dict) and not val["15m"].empty
        for d in pd.to_datetime(val["15m"]["timestamp"], utc=True).dt.tz_convert("Asia/Kolkata").dt.date.unique()
    })
    n_days = len(all_dates)
    tr_end = all_dates[int(n_days * 0.55)]
    va_start = all_dates[int(n_days * 0.58)]
    va_end = all_dates[int(n_days * 0.72)]
    te_start = all_dates[int(n_days * 0.75)]

    for sym, val in ds.items():
        if sym.startswith("^") or not isinstance(val, dict) or val.get("15m") is None or len(val["15m"]) < 40:
            continue
        fdf = extract_intraday_feature_frame(val["15m"])
        dates_col = fdf["date_ist"].to_numpy()
        for i in range(25, len(fdf) - 2, 2):
            lbl = _compute_same_day_path_label(fdf, i)
            if lbl is None:
                continue
            row = fdf.iloc[i]
            x_vec = row[INTRADAY_FEATURES].to_numpy(dtype=np.float32)
            if np.isnan(x_vec).any() or np.isinf(x_vec).any():
                continue

            regime = "trend" if (row["adx_14"] >= 20.0 or row["rvol_20"] >= 1.45 or abs(row["orb_pos"]) >= 0.85) else "reversion"
            bucket = rows_by_regime[regime]
            cur_d = dates_col[i]
            if cur_d <= tr_end:
                bucket["tr_X"].append(x_vec)
                bucket["tr_y"].append(lbl)
            elif va_start <= cur_d <= va_end:
                bucket["va_X"].append(x_vec)
                bucket["va_y"].append(lbl)
            elif cur_d >= te_start:
                bucket["te_X"].append(x_vec)
                bucket["te_y"].append(lbl)

    report = {
        "splits": f"Train<={tr_end} | Val={va_start}..{va_end} | BlindOOS>={te_start}",
        "regimes": {},
    }
    out_paths = {"trend": INTRADAY_TREND_PATH, "reversion": INTRADAY_REVERSION_PATH}

    for rkey, bucket in rows_by_regime.items():
        X_tr = pd.DataFrame(np.asarray(bucket["tr_X"], dtype=np.float32), columns=INTRADAY_FEATURES)
        y_tr = np.asarray(bucket["tr_y"], dtype=np.int64)
        X_va = pd.DataFrame(np.asarray(bucket["va_X"], dtype=np.float32), columns=INTRADAY_FEATURES)
        y_va = np.asarray(bucket["va_y"], dtype=np.int64)
        X_te = pd.DataFrame(np.asarray(bucket["te_X"], dtype=np.float32), columns=INTRADAY_FEATURES)
        y_te = np.asarray(bucket["te_y"], dtype=np.int64)

        params = {
            "objective": "binary",
            "metric": "auc",
            "learning_rate": 0.03,
            "num_leaves": 15,
            "max_depth": 4,
            "min_data_in_leaf": 60,
            "feature_fraction": 0.75,
            "bagging_fraction": 0.80,
            "bagging_freq": 1,
            "lambda_l2": 8.0,
            "num_threads": 4,
            "verbose": -1,
            "seed": 42,
        }
        dtrain = lgb.Dataset(X_tr, label=y_tr)
        dval = lgb.Dataset(X_va, label=y_va, reference=dtrain)
        booster = lgb.train(
            params,
            dtrain,
            num_boost_round=220,
            valid_sets=[dval],
            callbacks=[lgb.early_stopping(stopping_rounds=30, verbose=False)],
        )
        booster.save_model(out_paths[rkey])
        p_te = booster.predict(X_te)
        metrics = evaluate_classification_and_calibration(y_te, p_te)
        report["regimes"][rkey] = {
            "artifact": os.path.basename(out_paths[rkey]),
            "train_samples": int(len(X_tr)),
            "val_samples": int(len(X_va)),
            "oos_samples": int(len(X_te)),
            "trees": int(booster.num_trees()),
            "oos_auc": metrics["auc_roc"],
            "oos_brier": metrics["brier_score"],
        }
        logger.info(
            "Intraday %-9s -> %s (%d trees | train=%d | OOS=%d) OOS AUC=%.4f Brier=%.4f",
            rkey, os.path.basename(out_paths[rkey]), booster.num_trees(), len(X_tr), len(X_te), metrics["auc_roc"], metrics["brier_score"],
        )

    with open(REPORT_PATH, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)
    return report


if __name__ == "__main__":
    train_intraday_models()
