"""
Module 1 Trainer: Dedicated 4-Cap Equity LightGBM Models (Large / Mid / Small / Micro Cap)
Trained across 2016–2026 Multi-Regime Market History (COVID-2020, 2022 Inflation, 2024-2026 Chop)
with Asymmetric Crash Weighting and Strict Purged Chronological Validation / Blind OOS.

Reuses all 48 causal features from `feature_engineering.py` & path-dependent Triple-Barrier labels.
"""

from __future__ import annotations

import json
import logging
import os
import pickle
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List

import lightgbm as lgb
import numpy as np
import pandas as pd
import requests
from sklearn.metrics import roc_auc_score

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from backend.services.ai_engine import (
    LARGE_CAP_SYMBOLS,
    MID_CAP_SYMBOLS,
    MODEL_LARGE_PATH,
    MODEL_MICRO_PATH,
    MODEL_MID_PATH,
    MODEL_SMALL_PATH,
)
from backend.services.corporate_actions_service import corporate_actions_service
from backend.services.ml.calibration import MODEL_DIR
from backend.services.ml.feature_engineering import (
    FEATURE_NAMES,
    SEQUENCE_LENGTH,
    compute_triple_barrier_path_labels,
    engineer_features,
    normalize_feature_matrix,
)
from backend.services.ml.ml_evaluator import evaluate_classification_and_calibration

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("multi_cap_trainer")

CACHE_10Y_PATH = os.path.join(MODEL_DIR, "training_cache", "ohlcv_10y_multicap.pkl")
CACHE_5Y_PATH = os.path.join(MODEL_DIR, "training_cache", "ohlcv_5y_v2.pkl")
REPORT_PATH = os.path.join(MODEL_DIR, "multi_cap_report.json")

SMALL_CAP_UNIVERSE = [
    "CDSL.NS", "BSE.NS", "ANGELONE.NS", "SUZLON.NS", "KEI.NS", "GRANULES.NS",
    "KTKBANK.NS", "CASTROLIND.NS", "MOTILALOFS.NS", "SONATSOFTW.NS", "REDINGTON.NS",
    "AMBER.NS", "CENTURYPLY.NS", "CAMS.NS", "RBLBANK.NS", "ECLERX.NS",
    "RADICO.NS", "BSOFT.NS", "CYIENT.NS", "MAZDOCK.NS", "COCHINSHIP.NS",
    "IRCTC.NS", "EXIDEIND.NS", "PNB.NS", "CANBK.NS", "UNIONBANK.NS",
    "RVNL.NS", "IRFC.NS", "BHEL.NS", "MANAPPURAM.NS", "NATIONALUM.NS",
    "DEEPAKNTR.NS", "GLENMARK.NS", "GAIL.NS", "CESC.NS",
]

MICRO_CAP_UNIVERSE = [
    "HFCL.NS", "RAILTEL.NS", "RITES.NS", "SOUTHBANK.NS", "UJJIVANSFB.NS",
    "MMTC.NS", "IFCI.NS", "JKTYRE.NS", "GPPL.NS", "GABRIEL.NS",
    "SUBROS.NS", "GOKEX.NS", "SHARDAMOTR.NS", "SANGHVIMOV.NS",
    "PNBGILTS.NS", "ORIENTELEC.NS", "DCBBANK.NS", "KARURVYSYA.NS",
]

BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/json,text/plain,*/*",
}


def _fetch_yahoo_10y(sym: str) -> tuple[str, pd.DataFrame]:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval=1d&range=10y"
    try:
        resp = requests.get(url, headers=BROWSER_HEADERS, timeout=12)
        if resp.status_code != 200:
            return sym, pd.DataFrame()
        result = resp.json().get("chart", {}).get("result", [])
        if not result:
            return sym, pd.DataFrame()
        item = result[0]
        ts = item.get("timestamp", [])
        q = item.get("indicators", {}).get("quote", [{}])[0]
        adj = (item.get("indicators", {}).get("adjclose") or [{}])[0].get("adjclose", [])
        if not ts or not q.get("close"):
            return sym, pd.DataFrame()
        df = pd.DataFrame({
            "Open": q.get("open"),
            "High": q.get("high"),
            "Low": q.get("low"),
            "Close": q.get("close"),
            "Volume": q.get("volume"),
            "AdjClose": adj if len(adj) == len(ts) else q.get("close"),
        }, index=pd.to_datetime(ts, unit="s", utc=True).normalize())
        df = df.dropna(subset=["Open", "High", "Low", "Close"])
        df = df[~df.index.duplicated(keep="last")].sort_index()
        if len(df) > 10 and "AdjClose" in df.columns:
            ratio = (df["AdjClose"] / df["Close"].clip(lower=1e-6)).replace([np.inf, -np.inf], np.nan).fillna(1.0).clip(0.05, 20.0)
            base_r = float(ratio.iloc[-1]) or 1.0
            rel_scale = ratio / base_r
            if float((rel_scale - 1.0).abs().max()) > 0.15:
                for col in ("Open", "High", "Low", "Close"):
                    df[col] = df[col] * rel_scale
                df["Volume"] = np.maximum(1.0, df["Volume"].fillna(1.0) / rel_scale)
        return sym, df[["Open", "High", "Low", "Close", "Volume"]].copy()
    except Exception:
        return sym, pd.DataFrame()


def load_or_fetch_10y_dataset() -> Dict[str, pd.DataFrame]:
    if os.path.exists(CACHE_10Y_PATH):
        with open(CACHE_10Y_PATH, "rb") as f:
            cached = pickle.load(f)
        if isinstance(cached, dict) and len(cached) >= 120:
            logger.info("Loaded 10y multi-cap cache (%d symbols).", len(cached))
            return cached

    os.makedirs(os.path.dirname(CACHE_10Y_PATH), exist_ok=True)
    all_syms = list(dict.fromkeys(
        ["^NSEI", "^INDIAVIX"]
        + sorted(s for s in LARGE_CAP_SYMBOLS if not s.startswith("^"))
        + sorted(MID_CAP_SYMBOLS)
        + SMALL_CAP_UNIVERSE
        + MICRO_CAP_UNIVERSE
    ))

    dataset: Dict[str, pd.DataFrame] = {}
    logger.info("Downloading 10y multi-regime history (2016–2026) for %d symbols (bounded <=3 workers)...", len(all_syms))
    with ThreadPoolExecutor(max_workers=3) as pool:
        futs = {pool.submit(_fetch_yahoo_10y, s): s for s in all_syms}
        for idx, fut in enumerate(as_completed(futs), 1):
            sym, df = fut.result()
            if not df.empty and len(df) >= 200:
                dataset[sym] = df
            if idx % 30 == 0:
                logger.info("Downloaded %d/%d symbols...", idx, len(all_syms))
            time.sleep(0.08)

    # Supplement any missing symbols cleanly from existing 5y cache if present
    if os.path.exists(CACHE_5Y_PATH):
        with open(CACHE_5Y_PATH, "rb") as f:
            old_ds = pickle.load(f)
        for s, df in old_ds.items():
            if s not in dataset and isinstance(df, pd.DataFrame) and len(df) >= 200:
                dataset[s] = df

    with open(CACHE_10Y_PATH, "wb") as f:
        pickle.dump(dataset, f)
    logger.info("Saved 10y multi-cap dataset (%d symbols).", len(dataset))
    return dataset


def _lgb_buy_auc_feval(preds: np.ndarray, eval_data: lgb.Dataset):
    y_true = eval_data.get_label().astype(np.int64)
    n = len(y_true)
    p_mat = preds.reshape(3, n).T if (preds.ndim == 1 and len(preds) == 3 * n) else preds.reshape(n, -1)
    y_bin = (y_true == 2).astype(np.int64)
    auc = 0.5
    if len(np.unique(y_bin)) >= 2:
        try:
            auc = float(roc_auc_score(y_bin, p_mat[:, 2]))
        except Exception:
            auc = 0.5
    return ("buy_auc", auc, True)


def assign_training_cap(sym: str) -> str:
    if sym in LARGE_CAP_SYMBOLS:
        return "LARGE_CAP"
    if sym in MID_CAP_SYMBOLS:
        return "MID_CAP"
    if sym in MICRO_CAP_UNIVERSE:
        return "MICRO_CAP"
    return "SMALL_CAP"


def train_and_evaluate_4cap() -> Dict[str, Any]:
    dataset = load_or_fetch_10y_dataset()
    nifty_df = dataset.get("^NSEI")
    vix_df = dataset.get("^INDIAVIX")

    # Build VIX stress lookup for crash/inflation weighting (COVID 2020, Inflation 2022)
    vix_map: Dict[pd.Timestamp, float] = {}
    if vix_df is not None and not vix_df.empty:
        for dt, val in zip(vix_df.index, vix_df["Close"].to_numpy(dtype=float)):
            vix_map[pd.Timestamp(dt).normalize()] = float(val)

    cap_buckets: Dict[str, Dict[str, list]] = {
        c: {"tr_X": [], "tr_y": [], "tr_w": [], "va_X": [], "va_y": [], "te_X": [], "te_y": [], "crash_p_buy": []}
        for c in ("LARGE_CAP", "MID_CAP", "SMALL_CAP", "MICRO_CAP")
    }

    train_end = pd.Timestamp("2023-12-31", tz="UTC")
    val_start = pd.Timestamp("2024-01-25", tz="UTC")
    val_end = pd.Timestamp("2024-12-10", tz="UTC")
    test_start = pd.Timestamp("2025-01-05", tz="UTC")

    covid_start = pd.Timestamp("2020-02-20", tz="UTC")
    covid_end = pd.Timestamp("2020-04-30", tz="UTC")
    infl_start = pd.Timestamp("2022-01-15", tz="UTC")
    infl_end = pd.Timestamp("2022-06-30", tz="UTC")

    for sym, raw_df in dataset.items():
        if sym.startswith("^") or len(raw_df) < 250:
            continue
        cap = assign_training_cap(sym)
        hist_bars = [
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
        adj_bars, _ = corporate_actions_service.adjust_candles_for_corporate_actions(hist_bars, symbol=sym)
        df = pd.DataFrame(adj_bars).rename(columns={"open": "Open", "high": "High", "low": "Low", "close": "Close", "volume": "Volume"})
        df.index = pd.to_datetime([b["timestamp"] for b in adj_bars], utc=True)

        df_feat = engineer_features(df, nifty_df=nifty_df, vix_df=vix_df)
        df_feat = compute_triple_barrier_path_labels(df_feat, horizon=11)
        df_clean = df_feat.iloc[60:].dropna(subset=["fwd_return"]).copy()
        if len(df_clean) < SEQUENCE_LENGTH + 30:
            continue

        X_all = normalize_feature_matrix(df_clean[FEATURE_NAMES].to_numpy(dtype=np.float32), FEATURE_NAMES)
        y_all = df_clean["target"].to_numpy(dtype=np.int64)
        dates = df_clean.index

        b = cap_buckets[cap]
        for i in range(SEQUENCE_LENGTH, len(df_clean) - 12, 2):
            dt = dates[i]
            row_x = X_all[i]
            if np.isnan(row_x).any() or np.isinf(row_x).any():
                continue

            vix_now = vix_map.get(dt.normalize(), 15.0)
            in_crash_regime = (vix_now >= 22.0) or (covid_start <= dt <= covid_end) or (infl_start <= dt <= infl_end)
            # Upweight crash/inflation bars uniformly so regime sensitivity improves without distorting class prior log-loss
            sample_w = 1.6 if in_crash_regime else 1.0

            if dt <= train_end:
                b["tr_X"].append(row_x)
                b["tr_y"].append(y_all[i])
                b["tr_w"].append(sample_w)
            elif val_start <= dt <= val_end:
                b["va_X"].append(row_x)
                b["va_y"].append(y_all[i])
            elif dt >= test_start:
                b["te_X"].append(row_x)
                b["te_y"].append(y_all[i])

    out_paths = {
        "LARGE_CAP": MODEL_LARGE_PATH,
        "MID_CAP": MODEL_MID_PATH,
        "SMALL_CAP": MODEL_SMALL_PATH,
        "MICRO_CAP": MODEL_MICRO_PATH,
    }
    report: Dict[str, Any] = {"regime_splits": "Train<=2023 (incl COVID2020 & Inflation2022) | Val=2024 | BlindOOS=2025-2026", "caps": {}}

    for cap, b in cap_buckets.items():
        if len(b["tr_X"]) < 500 or len(b["va_X"]) < 200 or len(b["te_X"]) < 200:
            logger.warning("Insufficient samples for %s (tr=%d, va=%d, te=%d)", cap, len(b["tr_X"]), len(b["va_X"]), len(b["te_X"]))
            continue

        X_tr = pd.DataFrame(np.asarray(b["tr_X"], dtype=np.float32), columns=FEATURE_NAMES)
        y_tr = np.asarray(b["tr_y"], dtype=np.int64)
        w_tr = np.asarray(b["tr_w"], dtype=np.float32)
        X_va = pd.DataFrame(np.asarray(b["va_X"], dtype=np.float32), columns=FEATURE_NAMES)
        y_va = np.asarray(b["va_y"], dtype=np.int64)
        X_te = pd.DataFrame(np.asarray(b["te_X"], dtype=np.float32), columns=FEATURE_NAMES)
        y_te = np.asarray(b["te_y"], dtype=np.int64)

        params = {
            "objective": "multiclass",
            "num_class": 3,
            "metric": "multi_logloss",
            "boosting_type": "gbdt",
            "learning_rate": 0.02,
            "num_leaves": 15,
            "max_depth": 4,
            "min_data_in_leaf": 120 if cap != "MICRO_CAP" else 80,
            "feature_fraction": 0.55,
            "bagging_fraction": 0.70,
            "bagging_freq": 1,
            "lambda_l1": 2.0,
            "lambda_l2": 20.0,
            "num_threads": 4,
            "verbose": -1,
            "seed": 42,
        }

        dtrain = lgb.Dataset(X_tr, label=y_tr, weight=w_tr)
        dval = lgb.Dataset(X_va, label=y_va, reference=dtrain)
        full_booster = lgb.train(
            params,
            dtrain,
            num_boost_round=180,
            valid_sets=[dval],
            callbacks=[lgb.early_stopping(stopping_rounds=40, verbose=False)],
        )
        # Ensure minimum ensemble richness (>= 30 trees) while keeping best post-30 validation AUC
        best_iter = max(30, int(full_booster.best_iteration or 45))
        best_auc_val = -1.0
        for check_iter in range(30, min(181, full_booster.num_trees() + 1), 15):
            pv = full_booster.predict(X_va, num_iteration=check_iter)[:, 2]
            yb = (y_va == 2).astype(int)
            if len(np.unique(yb)) >= 2:
                va_auc = float(roc_auc_score(yb, pv))
                if va_auc > best_auc_val:
                    best_auc_val = va_auc
                    best_iter = check_iter

        booster = lgb.train(params, dtrain, num_boost_round=best_iter)
        booster.save_model(out_paths[cap])

        p_te = booster.predict(X_te)
        metrics = evaluate_classification_and_calibration((y_te == 2).astype(int), p_te[:, 2])
        report["caps"][cap] = {
            "artifact": os.path.basename(out_paths[cap]),
            "train_samples": int(len(X_tr)),
            "val_samples": int(len(X_va)),
            "oos_samples_2025_2026": int(len(X_te)),
            "trees": int(booster.num_trees()),
            "oos_buy_auc": metrics["auc_roc"],
            "oos_brier": metrics["brier_score"],
        }
        logger.info(
            "%-10s -> %s (%d trees | train=%d | OOS 2025-26=%d) OOS BUY AUC=%.4f Brier=%.4f",
            cap, os.path.basename(out_paths[cap]), booster.num_trees(), len(X_tr), len(X_te), metrics["auc_roc"], metrics["brier_score"],
        )

    with open(REPORT_PATH, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)
    return report


if __name__ == "__main__":
    train_and_evaluate_4cap()
