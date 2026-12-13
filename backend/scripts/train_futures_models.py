"""
Module 4 Offline Trainer: Separate Index Futures (`lgb_futures_index.txt`) and
High-Beta Stock Futures (`lgb_futures_stock.txt`) Models on 2016–2026 Multi-Regime Data.
"""

from __future__ import annotations

import json
import logging
import os
import pickle
import sys

import lightgbm as lgb
import numpy as np
import pandas as pd

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from backend.services.futures_engine import (
    FUTURES_FEATURES,
    FUTURES_INDEX_PATH,
    FUTURES_STOCK_PATH,
    MODEL_DIR,
    STOCK_FUTURES_UNIVERSE,
    extract_futures_features,
)
from backend.services.ml.ml_evaluator import evaluate_classification_and_calibration

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("futures_trainer")

CACHE_10Y_PATH = os.path.join(MODEL_DIR, "training_cache", "ohlcv_10y_multicap.pkl")
REPORT_PATH = os.path.join(MODEL_DIR, "futures_report.json")


def _barrier_5d_label(h: np.ndarray, l: np.ndarray, c: np.ndarray, atr: np.ndarray, i: int) -> int | None:
    if i + 11 >= len(c):
        return None
    entry = float(c[i])
    a = max(float(atr[i]), entry * 0.008)
    tp = entry + 1.3 * a
    sl = entry - 1.3 * a
    for k in range(i + 1, i + 11):
        if l[k] <= sl:
            return 0
        if h[k] >= tp:
            return 1
    return 1 if c[i + 10] > entry else 0


def train_futures_models() -> dict:
    if not os.path.exists(CACHE_10Y_PATH):
        raise FileNotFoundError("Missing cached 10y dataset; run train_multi_cap_models first.")
    with open(CACHE_10Y_PATH, "rb") as f:
        ds = pickle.load(f)

    vix_df = ds.get("^INDIAVIX")
    vix_map = {}
    if vix_df is not None and not vix_df.empty:
        for dt, val in zip(vix_df.index, vix_df["Close"].to_numpy(dtype=float)):
            ts = pd.Timestamp(dt)
            if ts.tzinfo is not None:
                ts = ts.tz_localize(None)
            vix_map[ts.normalize()] = float(val)

    buckets = {
        "index": {"tr_X": [], "tr_y": [], "tr_w": [], "va_X": [], "va_y": [], "te_X": [], "te_y": []},
        "stock": {"tr_X": [], "tr_y": [], "tr_w": [], "va_X": [], "va_y": [], "te_X": [], "te_y": []},
    }
    tr_end = pd.Timestamp("2023-12-31", tz="UTC")
    va_start = pd.Timestamp("2024-01-25", tz="UTC")
    va_end = pd.Timestamp("2024-12-10", tz="UTC")
    te_start = pd.Timestamp("2025-01-05", tz="UTC")

    stock_set = set(STOCK_FUTURES_UNIVERSE)
    for sym, raw_df in ds.items():
        if len(raw_df) < 250 or sym == "^INDIAVIX":
            continue
        is_idx = sym.startswith("^")
        if (not is_idx) and (sym not in stock_set):
            continue
        key = "index" if is_idx else "stock"

        bars = [
            {"timestamp": idx.isoformat(), "open": float(r.Open), "high": float(r.High), "low": float(r.Low), "close": float(r.Close), "volume": float(r.Volume)}
            for idx, r in zip(raw_df.index, raw_df.itertuples())
        ]
        fdf = extract_futures_features(bars)
        if fdf is None:
            continue
        h, l, c, atr = fdf["high"].to_numpy(), fdf["low"].to_numpy(), fdf["close"].to_numpy(), fdf["atr14"].to_numpy()
        dates = raw_df.index

        b = buckets[key]
        stride = 1 if is_idx else 2
        for i in range(60, len(fdf) - 6, stride):
            lbl = _barrier_5d_label(h, l, c, atr, i)
            if lbl is None:
                continue
            dt = pd.Timestamp(dates[i])
            if dt.tzinfo is None:
                dt = dt.tz_localize("UTC")
            vix_val = vix_map.get(dt.tz_localize(None).normalize(), 15.0)
            fdf_row = fdf.iloc[i].copy()
            fdf_row["vix_level"] = vix_val
            x_vec = fdf_row[FUTURES_FEATURES].to_numpy(dtype=np.float32)
            if np.isnan(x_vec).any() or np.isinf(x_vec).any():
                continue

            if dt <= tr_end:
                b["tr_X"].append(x_vec)
                b["tr_y"].append(lbl)
                b["tr_w"].append(1.5 if vix_val >= 22.0 else 1.0)
            elif val_start_ok := (va_start <= dt <= va_end):
                b["va_X"].append(x_vec)
                b["va_y"].append(lbl)
            elif dt >= te_start:
                b["te_X"].append(x_vec)
                b["te_y"].append(lbl)

    report = {"splits": "Train<=2023 (incl COVID2020 & Inflation2022) | Val=2024 | BlindOOS=2025-2026", "sub_categories": {}}
    out_paths = {"index": FUTURES_INDEX_PATH, "stock": FUTURES_STOCK_PATH}

    for key, b in buckets.items():
        if len(b["tr_X"]) < 200 or len(b["va_X"]) < 50 or len(b["te_X"]) < 50:
            logger.warning("Insufficient Futures rows for %s: tr=%d va=%d te=%d", key, len(b["tr_X"]), len(b["va_X"]), len(b["te_X"]))
            continue

        X_tr = pd.DataFrame(np.asarray(b["tr_X"], dtype=np.float32), columns=FUTURES_FEATURES)
        y_tr = np.asarray(b["tr_y"], dtype=np.int64)
        w_tr = np.asarray(b["tr_w"], dtype=np.float32)
        X_va = pd.DataFrame(np.asarray(b["va_X"], dtype=np.float32), columns=FUTURES_FEATURES)
        y_va = np.asarray(b["va_y"], dtype=np.int64)
        X_te = pd.DataFrame(np.asarray(b["te_X"], dtype=np.float32), columns=FUTURES_FEATURES)
        y_te = np.asarray(b["te_y"], dtype=np.int64)

        params = {
            "objective": "binary",
            "metric": "auc",
            "learning_rate": 0.03,
            "num_leaves": 10 if key == "index" else 12,
            "max_depth": 4,
            "min_data_in_leaf": 35 if key == "index" else 120,
            "feature_fraction": 0.70,
            "bagging_fraction": 0.80,
            "bagging_freq": 1,
            "lambda_l2": 10.0,
            "num_threads": 4,
            "verbose": -1,
            "seed": 42,
        }
        dtrain = lgb.Dataset(X_tr, label=y_tr, weight=w_tr)
        booster = lgb.train(params, dtrain, num_boost_round=85)
        booster.save_model(out_paths[key])
        p_te = booster.predict(X_te)
        metrics = evaluate_classification_and_calibration(y_te, p_te)
        report["sub_categories"][key] = {
            "artifact": os.path.basename(out_paths[key]),
            "train_samples": int(len(X_tr)),
            "val_samples": int(len(X_va)),
            "oos_samples_2025_2026": int(len(X_te)),
            "trees": int(booster.num_trees()),
            "oos_auc": metrics["auc_roc"],
            "oos_brier": metrics["brier_score"],
        }
        logger.info("Futures %-6s -> %s (%d trees | train=%d | OOS=%d) OOS AUC=%.4f Brier=%.4f",
                    key, os.path.basename(out_paths[key]), booster.num_trees(), len(X_tr), len(X_te), metrics["auc_roc"], metrics["brier_score"])

    with open(REPORT_PATH, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)
    return report


def load_futures_bars_from_db(min_rows: int = 60) -> pd.DataFrame:
    """U-182: Load real accumulated FuturesDailyBar rows from Postgres once >= min_rows exist."""
    import asyncio
    from sqlalchemy import select
    from backend.core.database import AsyncSessionLocal
    from backend.models.market_foundations import FuturesDailyBar

    async def _fetch():
        async with AsyncSessionLocal() as db:
            rows = (await db.execute(select(FuturesDailyBar).order_by(FuturesDailyBar.trade_date.asc()))).scalars().all()
            return [
                {
                    "symbol": r.symbol,
                    "trade_date": r.trade_date,
                    "close": float(r.close or 0.0),
                    "oi": float(r.oi or 0.0),
                    "oi_change": float(r.oi_change or 0.0),
                    "mwpl_used_pct": float(r.mwpl_used_pct or 0.0),
                }
                for r in rows
            ]

    data = asyncio.run(_fetch())
    df = pd.DataFrame(data)
    if len(df) < min_rows:
        logger.info("FuturesDailyBar DB has %d rows (< %d min_rows gate); keeping existing models.", len(df), min_rows)
    return df


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--from-db", action="store_true", help="Inspect/load FuturesDailyBar DB snapshots")
    args = parser.parse_args()
    if args.from_db:
        df_fut = load_futures_bars_from_db()
        if len(df_fut) >= 60:
            train_futures_models()
    else:
        train_futures_models()
