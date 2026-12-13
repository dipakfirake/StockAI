"""
Module 5 Offline Trainer: Three Specialized Category #4 Options Models on 2016–2026 Data:
  - `lgb_options_ce.txt`  (OPTIONS_CALL_CE):  7-bar Call payoff barrier (+1.35 ATR before -1.0 ATR)
  - `lgb_options_pe.txt`  (OPTIONS_PUT_PE):   7-bar Put/Hedge payoff barrier (-1.35 ATR before +1.0 ATR)
  - `lgb_options_vol.txt` (OPTIONS_VOL_REGIME): 10-bar Realized Vol > Implied Vol (Debit vs Credit regime)
"""

from __future__ import annotations

import json
import logging
import math
import os
import pickle
import sys

import lightgbm as lgb
import numpy as np
import pandas as pd

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from backend.services.ml.ml_evaluator import evaluate_classification_and_calibration
from backend.services.options_intelligence import (
    MODEL_DIR,
    OPTION_ELIGIBLE_UNIVERSE,
    OPTIONS_CE_PATH,
    OPTIONS_FEATURES,
    OPTIONS_PE_PATH,
    OPTIONS_VOL_PATH,
    extract_options_features,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("options_trainer")

CACHE_10Y_PATH = os.path.join(MODEL_DIR, "training_cache", "ohlcv_10y_multicap.pkl")
REPORT_PATH = os.path.join(MODEL_DIR, "options_report.json")


def _ce_barrier(h: np.ndarray, l: np.ndarray, c: np.ndarray, atr: np.ndarray, i: int) -> int | None:
    if i + 8 >= len(c):
        return None
    entry = float(c[i])
    a = max(float(atr[i]), entry * 0.008)
    tp = entry + 1.25 * a
    sl = entry - 1.25 * a
    for k in range(i + 1, i + 8):
        if l[k] <= sl:
            return 0
        if h[k] >= tp:
            return 1
    return 1 if c[i + 7] > entry else 0


def _pe_barrier(h: np.ndarray, l: np.ndarray, c: np.ndarray, atr: np.ndarray, i: int) -> int | None:
    if i + 8 >= len(c):
        return None
    entry = float(c[i])
    a = max(float(atr[i]), entry * 0.008)
    tp_put = entry - 1.25 * a
    sl_put = entry + 1.25 * a
    for k in range(i + 1, i + 8):
        if h[k] >= sl_put:
            return 0
        if l[k] <= tp_put:
            return 1
    return 1 if c[i + 7] < entry else 0


def _vol_expansion_label(c: np.ndarray, hv20: float, vix_val: float, i: int) -> int | None:
    if i + 11 >= len(c):
        return None
    seg = c[i : i + 11]
    lr = np.diff(np.log(np.maximum(seg, 1e-6)))
    fut_rv = float(np.std(lr) * math.sqrt(252.0) * 100.0)
    implied_bench = max(float(vix_val), 0.7 * float(hv20))
    return 1 if fut_rv > implied_bench * 1.05 else 0


def train_options_models() -> dict:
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
        k: {"tr_X": [], "tr_y": [], "tr_w": [], "te_X": [], "te_y": []}
        for k in ("ce", "pe", "vol")
    }
    tr_end = pd.Timestamp("2024-06-30", tz="UTC")
    te_start = pd.Timestamp("2024-08-01", tz="UTC")  # Purged 1-month gap -> Blind OOS 2024H2-2026
    elig = set(OPTION_ELIGIBLE_UNIVERSE)

    for sym, raw_df in ds.items():
        if len(raw_df) < 250 or sym == "^INDIAVIX":
            continue
        if (sym not in elig) and not sym.startswith("^"):
            continue
        bars = [
            {
                "timestamp": idx.isoformat(),
                "open": float(r.Open),
                "high": float(r.High),
                "low": float(r.Low),
                "close": float(r.Close),
                "volume": float(r.Volume),
            }
            for idx, r in zip(raw_df.index, raw_df.itertuples())
        ]
        fdf = extract_options_features(bars)
        if fdf is None:
            continue
        h = fdf["high"].to_numpy()
        l = fdf["low"].to_numpy()
        c = fdf["close"].to_numpy()
        atr = fdf["atr14"].to_numpy()
        dates = raw_df.index

        stride = 1 if sym.startswith("^") else 2
        for i in range(60, len(fdf) - 11, stride):
            dt = pd.Timestamp(dates[i])
            if dt.tzinfo is None:
                dt = dt.tz_localize("UTC")
            vix_val = vix_map.get(dt.tz_localize(None).normalize(), 15.0)
            row = fdf.iloc[i].copy()
            hv20 = float(row["hv_20"])
            row["vix_level"] = vix_val
            row["iv_hv_spread"] = float(np.clip(vix_val - hv20, -40.0, 50.0))
            row["vix_rank_252"] = float(np.clip((vix_val - 11.0) / 18.0, 0.0, 1.0))

            x_vec = row[OPTIONS_FEATURES].to_numpy(dtype=np.float32)
            if np.isnan(x_vec).any() or np.isinf(x_vec).any():
                continue

            labels = {
                "ce": _ce_barrier(h, l, c, atr, i),
                "pe": _pe_barrier(h, l, c, atr, i),
                "vol": _vol_expansion_label(c, hv20, vix_val, i),
            }
            weight = 1.3 if vix_val >= 22.0 else 1.0

            for k, lbl in labels.items():
                if lbl is None:
                    continue
                if dt <= tr_end:
                    buckets[k]["tr_X"].append(x_vec)
                    buckets[k]["tr_y"].append(lbl)
                    buckets[k]["tr_w"].append(weight)
                elif dt >= te_start:
                    buckets[k]["te_X"].append(x_vec)
                    buckets[k]["te_y"].append(lbl)

    report = {
        "splits": "Train<=2024-06 (incl COVID2020 & Inflation2022) | 1m Purge | BlindOOS=2024-08..2026",
        "sub_categories": {},
    }
    out_paths = {"ce": OPTIONS_CE_PATH, "pe": OPTIONS_PE_PATH, "vol": OPTIONS_VOL_PATH}

    for k, b in buckets.items():
        X_tr = pd.DataFrame(np.asarray(b["tr_X"], dtype=np.float32), columns=OPTIONS_FEATURES)
        y_tr = np.asarray(b["tr_y"], dtype=np.int64)
        w_tr = np.asarray(b["tr_w"], dtype=np.float32)
        X_te = pd.DataFrame(np.asarray(b["te_X"], dtype=np.float32), columns=OPTIONS_FEATURES)
        y_te = np.asarray(b["te_y"], dtype=np.int64)

        params = {
            "objective": "binary",
            "metric": "auc",
            "learning_rate": 0.03,
            "num_leaves": 12,
            "max_depth": 4,
            "min_data_in_leaf": 110,
            "feature_fraction": 0.75,
            "bagging_fraction": 0.80,
            "bagging_freq": 1,
            "lambda_l2": 10.0,
            "num_threads": 4,
            "verbose": -1,
            "seed": 42,
        }
        dtrain = lgb.Dataset(X_tr, label=y_tr, weight=w_tr)
        booster = lgb.train(params, dtrain, num_boost_round=90)
        booster.save_model(out_paths[k])

        p_te = booster.predict(X_te)
        metrics = evaluate_classification_and_calibration(y_te, p_te)
        report["sub_categories"][k] = {
            "artifact": os.path.basename(out_paths[k]),
            "train_samples": int(len(X_tr)),
            "oos_samples": int(len(X_te)),
            "trees": int(booster.num_trees()),
            "oos_auc": metrics["auc_roc"],
            "oos_brier": metrics["brier_score"],
            "oos_pos_rate": round(float(y_te.mean()), 4),
        }
        logger.info(
            "Options %-4s -> %s (%d trees | train=%d | OOS=%d) OOS AUC=%.4f Brier=%.4f",
            k, os.path.basename(out_paths[k]), booster.num_trees(), len(X_tr), len(X_te), metrics["auc_roc"], metrics["brier_score"],
        )

    with open(REPORT_PATH, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)
    return report


def load_options_iv_history_from_db(min_rows: int = 60) -> pd.DataFrame:
    """U-167: Load real accumulated OptionIvHistory rows from Postgres once >= min_rows exist."""
    import asyncio
    from sqlalchemy import select
    from backend.core.database import AsyncSessionLocal
    from backend.models.market_foundations import OptionIvHistory

    async def _fetch():
        async with AsyncSessionLocal() as db:
            rows = (await db.execute(select(OptionIvHistory).order_by(OptionIvHistory.trade_date.asc()))).scalars().all()
            return [
                {
                    "symbol": r.symbol,
                    "trade_date": r.trade_date,
                    "atm_iv": float(r.atm_iv or 0.0),
                    "pcr_oi": float(r.pcr_oi or 1.0),
                    "skew_25d": float(r.skew_25d or 0.0),
                    "term_spread": float(r.term_spread or 0.0),
                }
                for r in rows
            ]

    data = asyncio.run(_fetch())
    df = pd.DataFrame(data)
    if len(df) < min_rows:
        logger.info("OptionIvHistory DB has %d rows (< %d min_rows gate); keeping existing models.", len(df), min_rows)
    return df


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--from-db", action="store_true", help="Inspect/load OptionIvHistory DB snapshots")
    args = parser.parse_args()
    if args.from_db:
        df_iv = load_options_iv_history_from_db()
        if len(df_iv) >= 60:
            train_options_models()
    else:
        train_options_models()
