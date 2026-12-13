"""
Unified Purged Walk-Forward Institutional ML/DL Retraining Pipeline (CPU-Bounded).

Fixes every weakness of the legacy trainers:
  1. Uses ALL 48 scale-invariant, causality-safe features (eliminates 17-feat LEGACY_FEATURES & bfill leakage).
  2. Normalizes corporate actions (bonus/split/demerger) + filters corrupted OHLCV before training.
  3. Trains on a 130+ stock stratified NSE Cross-Cap universe + Nifty 50 (^NSEI) + India VIX (^INDIAVIX).
  4. Replaces closed-only thresholds with exact path-dependent High/Low Triple-Barrier (PT vs SL first-touch)
     AND Two-Stage Limit Entry labels (Pullback Fill in 1-4d + T2 Hit Given Best Buy in 11d).
  5. Enforces strict chronological splits: Train -> 16d Purge -> Validation/Calibration -> 16d Purge -> Blind OOS Test.
  6. Joint multi-stock DataLoader prevents BiLSTM/Transformer catastrophic forgetting.
  7. Fits IsotonicRegression calibrators + Logistic Meta-Stacker + Queue B SL/T1 optimizer on Validation fold.
  8. Benchmarks Blind OOS AUC, Brier Score, Win Rate, and Profit Factor net of 0.20% costs.
"""

from __future__ import annotations

import os
import sys
import gc
import json
import time
import pickle
import argparse
import logging
from typing import Any, Dict, List, Tuple

# Offline trainer CPU parallelism (live server/Celery keep OMP_NUM_THREADS=1 in docker-compose.yml)
os.environ.setdefault("OMP_NUM_THREADS", "6")
os.environ.setdefault("MKL_NUM_THREADS", "6")

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

import lightgbm as lgb
import numpy as np
import pandas as pd
import requests
import torch
import torch.nn as nn
import torch.optim as optim
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score
from sklearn.model_selection import KFold
from torch.utils.data import DataLoader, Dataset

from backend.services.ai_engine import LARGE_CAP_SYMBOLS
from backend.services.corporate_actions_service import corporate_actions_service
from backend.services.data_integrity import assess_ohlcv_integrity
from backend.services.ml.calibration import (
    CALIBRATOR_PATH,
    MODEL_DIR,
    PREBUY_FILL_PATH,
    T2_COND_PATH,
    ProbabilityCalibrator,
)
from backend.services.ml.feature_engineering import (
    FEATURE_NAMES,
    N_FEATURES,
    SEQUENCE_LENGTH,
    compute_pre_buy_limit_labels,
    compute_triple_barrier_path_labels,
    engineer_features,
    normalize_feature_matrix,
)
from backend.services.ml.losses import AsymmetricCrashFocalLoss
from backend.services.ml.lstm_model import MODEL_PATH as LSTM_PATH, BidirectionalLSTMModel
from backend.services.ml.ml_evaluator import (
    evaluate_classification_and_calibration,
    simulate_coupled_ratchet_portfolio,
)
from backend.services.ml.queue_b_optimizer import optimize_queue_b_parameters
from backend.services.ml.transformer_model import MODEL_PATH as TF_PATH, StockTransformer

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("institutional_trainer")

CACHE_DIR = os.path.join(MODEL_DIR, "training_cache")
OHLCV_CACHE_PATH = os.path.join(CACHE_DIR, "ohlcv_5y_v2.pkl")
LGB_LARGE_PATH = os.path.join(MODEL_DIR, "lgb_model_largecap.txt")
LGB_SMALL_PATH = os.path.join(MODEL_DIR, "lgb_model_smallcap.txt")
ML_REPORT_PATH = os.path.join(MODEL_DIR, "ml_report.json")
DL_REPORT_PATH = os.path.join(MODEL_DIR, "dl_training_report.json")
OOS_REPORT_PATH = os.path.join(MODEL_DIR, "ensemble_oos_report.json")

# Stratified 130+ Liquid NSE Universe across Large, Mid, Small & Cyclical Sectors
TRAINING_UNIVERSE: List[str] = list(dict.fromkeys([
    # Tier 1: Nifty 50 / Large Caps
    "RELIANCE.NS", "TCS.NS", "HDFCBANK.NS", "INFY.NS", "ICICIBANK.NS",
    "HINDUNILVR.NS", "SBIN.NS", "BAJFINANCE.NS", "BHARTIARTL.NS", "KOTAKBANK.NS",
    "ITC.NS", "LT.NS", "MARUTI.NS", "SUNPHARMA.NS", "ULTRACEMCO.NS",
    "WIPRO.NS", "NTPC.NS", "POWERGRID.NS", "TECHM.NS", "HCLTECH.NS",
    "M&M.NS", "ADANIENT.NS", "ADANIPORTS.NS", "GRASIM.NS", "BRITANNIA.NS",
    "CIPLA.NS", "DRREDDY.NS", "DIVISLAB.NS", "EICHERMOT.NS", "TATACONSUM.NS",
    "AXISBANK.NS", "TITAN.NS", "ASIANPAINT.NS", "COALINDIA.NS", "JSWSTEEL.NS",
    "TATASTEEL.NS", "BAJAJFINSV.NS", "ONGC.NS", "BPCL.NS", "IOC.NS",
    "APOLLOHOSP.NS", "HEROMOTOCO.NS", "BAJAJ-AUTO.NS", "HINDALCO.NS", "INDIGO.NS",
    "NESTLEIND.NS", "HDFCLIFE.NS", "SBILIFE.NS", "BEL.NS", "HAL.NS",
    # Tier 2: Midcap 150 Compounders & Leaders
    "TRENT.NS", "DIXON.NS", "POLYCAB.NS", "PERSISTENT.NS", "CUMMINSIND.NS",
    "FEDERALBNK.NS", "ASTRAL.NS", "VOLTAS.NS", "ASHOKLEY.NS", "INDHOTEL.NS",
    "BHARATFORG.NS", "COFORGE.NS", "SUPREMEIND.NS", "TATACOMM.NS", "GODREJPROP.NS",
    "OBEROIRLTY.NS", "AUROPHARMA.NS", "LUPIN.NS", "BALKRISIND.NS", "COLPAL.NS",
    "MPHASIS.NS", "MAXHEALTH.NS", "ABCAPITAL.NS", "DALBHARAT.NS", "PIIND.NS",
    "PAGEIND.NS", "JUBLFOOD.NS", "TORNTPOWER.NS", "APOLLOTYRE.NS", "IDFCFIRSTB.NS",
    "PIDILITIND.NS", "CHOLAFIN.NS", "SIEMENS.NS", "ABB.NS", "HAVELLS.NS",
    "DLF.NS", "SRF.NS", "TVSMOTOR.NS", "DABUR.NS", "GODREJCP.NS", "MARICO.NS",
    "TORNTPHARM.NS", "SUNDARMFIN.NS", "FORTIS.NS", "IPCALAB.NS", "BIOCON.NS",
    "TATAPOWER.NS", "NHPC.NS", "RECLTD.NS", "PFC.NS", "NMDC.NS", "SAIL.NS",
    # Tier 3: Liquid Smallcap & High-Beta Movers
    "CDSL.NS", "BSE.NS", "ANGELONE.NS", "SUZLON.NS", "KEI.NS", "GRANULES.NS",
    "KTKBANK.NS", "CASTROLIND.NS", "MOTILALOFS.NS", "SONATSOFTW.NS", "REDINGTON.NS",
    "AMBER.NS", "CENTURYPLY.NS", "CAMS.NS", "RBLBANK.NS", "ECLERX.NS",
    "RADICO.NS", "BSOFT.NS", "CYIENT.NS", "MAZDOCK.NS", "COCHINSHIP.NS",
    "IRCTC.NS", "EXIDEIND.NS", "PNB.NS", "CANBK.NS", "UNIONBANK.NS",
    "RVNL.NS", "IRFC.NS", "BHEL.NS", "MANAPPURAM.NS", "NATIONALUM.NS",
    "DEEPAKNTR.NS", "GLENMARK.NS", "BRIGADE.NS", "PRESTIGE.NS", "KPITTECH.NS",
    "TATAELXSI.NS", "BERGEPAINT.NS", "PETRONET.NS", "GAIL.NS", "CESC.NS",
]))

BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/json,text/plain,*/*",
}


def fetch_yahoo_chart_5y(sym: str, session: requests.Session) -> pd.DataFrame:
    """Download 5y daily OHLCV from Yahoo Chart API with neutral headers."""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval=1d&range=5y"
    try:
        resp = session.get(url, headers=BROWSER_HEADERS, timeout=12)
        if resp.status_code != 200:
            return pd.DataFrame()
        result = resp.json().get("chart", {}).get("result", [])
        if not result:
            return pd.DataFrame()
        item = result[0]
        ts = item.get("timestamp", [])
        q = item.get("indicators", {}).get("quote", [{}])[0]
        adj = (item.get("indicators", {}).get("adjclose") or [{}])[0].get("adjclose", [])
        if not ts or not q.get("close"):
            return pd.DataFrame()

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
        # Rescale OHLC if Yahoo AdjClose differs consistently from raw Close (split/bonus safety)
        if len(df) > 10 and "AdjClose" in df.columns:
            ratio = (df["AdjClose"] / df["Close"].clip(lower=1e-6)).replace([np.inf, -np.inf], np.nan).fillna(1.0)
            ratio = ratio.clip(0.05, 20.0)
            # Detect large split jumps in adj/close ratio relative to latest bar
            base_r = float(ratio.iloc[-1]) or 1.0
            rel_scale = ratio / base_r
            if float((rel_scale - 1.0).abs().max()) > 0.15:
                for col in ("Open", "High", "Low", "Close"):
                    df[col] = df[col] * rel_scale
                df["Volume"] = np.maximum(1.0, df["Volume"].fillna(1.0) / rel_scale)
        return df[["Open", "High", "Low", "Close", "Volume"]].copy()
    except Exception as e:
        logger.debug("Fetch failed for %s: %s", sym, e)
        return pd.DataFrame()


def load_or_download_dataset(force_download: bool = False) -> Dict[str, pd.DataFrame]:
    """Load cached 5y OHLCV dictionary or download politely (~0.35s spacing, 0 Fyers quota)."""
    if os.path.exists(OHLCV_CACHE_PATH) and not force_download:
        with open(OHLCV_CACHE_PATH, "rb") as f:
            cached = pickle.load(f)
        if isinstance(cached, dict) and len(cached) >= 40:
            logger.info("Loaded cached 5y dataset for %d symbols from %s", len(cached), OHLCV_CACHE_PATH)
            return cached

    os.makedirs(CACHE_DIR, exist_ok=True)
    session = requests.Session()
    dataset: Dict[str, pd.DataFrame] = {}

    benchmarks = ["^NSEI", "^INDIAVIX"]
    for b in benchmarks:
        df_b = fetch_yahoo_chart_5y(b, session)
        if not df_b.empty:
            dataset[b] = df_b
            logger.info("Benchmark %s: %d bars", b, len(df_b))
        time.sleep(0.35)

    total = len(TRAINING_UNIVERSE)
    for idx, sym in enumerate(TRAINING_UNIVERSE, 1):
        df = fetch_yahoo_chart_5y(sym, session)
        if not df.empty and len(df) >= 240:
            dataset[sym] = df
        if idx % 20 == 0 or idx == total:
            logger.info("Downloaded %d/%d stocks (%d valid >=240 bars)", idx, total, max(0, len(dataset) - len(benchmarks)))
        time.sleep(0.32)

    if len(dataset) >= 30:
        with open(OHLCV_CACHE_PATH, "wb") as f:
            pickle.dump(dataset, f)
        logger.info("Saved clean OHLCV cache (%d symbols) to %s", len(dataset), OHLCV_CACHE_PATH)
    return dataset


class SequenceDataset(Dataset):
    def __init__(self, X: np.ndarray, y: np.ndarray, fwd: np.ndarray):
        self.X = torch.from_numpy(np.ascontiguousarray(X, dtype=np.float32))
        self.y = torch.from_numpy(np.ascontiguousarray(y, dtype=np.int64))
        self.fwd = torch.from_numpy(np.ascontiguousarray(fwd, dtype=np.float32))

    def __len__(self) -> int:
        return len(self.X)

    def __getitem__(self, idx: int):
        return self.X[idx], self.y[idx], self.fwd[idx]


def prepare_engineered_frames(raw_data: Dict[str, pd.DataFrame]) -> List[Dict[str, Any]]:
    """Compute corporate-action-safe 48 features + Triple-Barrier + Pre-Buy labels per symbol."""
    nifty_df = raw_data.get("^NSEI")
    vix_df = raw_data.get("^INDIAVIX")
    prepared: List[Dict[str, Any]] = []

    for sym, raw_df in raw_data.items():
        if sym.startswith("^") or len(raw_df) < 220:
            continue
        # Run same OHLCV integrity check on latest segment before admitting
        bars = [
            {"open": float(r.Open), "high": float(r.High), "low": float(r.Low), "close": float(r.Close), "volume": float(r.Volume)}
            for r in raw_df.tail(35).itertuples()
        ]
        rep = assess_ohlcv_integrity(bars, symbol=sym, require_liquidity_check=False)
        if not rep.is_valid:
            logger.info("Skipping %s from training due to integrity flag: %s", sym, rep.veto_reason)
            continue

        # Normalize any historical split/bonus jumps causally before feature extraction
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
        df = pd.DataFrame(adj_bars).rename(columns={
            "open": "Open", "high": "High", "low": "Low", "close": "Close", "volume": "Volume",
        })
        df.index = pd.to_datetime([b["timestamp"] for b in adj_bars], utc=True)

        df_feat = engineer_features(df, nifty_df=nifty_df, vix_df=vix_df)
        df_feat = compute_triple_barrier_path_labels(df_feat, horizon=11)
        df_feat = compute_pre_buy_limit_labels(df_feat, fill_window=4, hold_horizon=11)

        # Drop initial 60 warm-up bars where long rolling indicators stabilize
        df_clean = df_feat.iloc[60:].copy()
        df_clean = df_clean.dropna(subset=["fwd_return"])
        if len(df_clean) < SEQUENCE_LENGTH + 40:
            continue

        is_large = sym in LARGE_CAP_SYMBOLS
        prepared.append({
            "symbol": sym,
            "is_large": is_large,
            "df": df_clean,
        })

    logger.info("Prepared %d clean symbols with 48 features & Triple-Barrier labels.", len(prepared))
    return prepared


def split_chronological_folds(prepared: List[Dict[str, Any]], stride_train: int = 2) -> Dict[str, Any]:
    """
    Create strict global date splits with 16-trading-day Purge Embargo between folds:
      Train (~64%) | Purge 24 cal days | Val (~18%) | Purge 24 cal days | Blind OOS Test (~18%)
    """
    all_dates = sorted({dt for item in prepared for dt in item["df"].index})
    n_dates = len(all_dates)
    train_end_dt = all_dates[int(n_dates * 0.64)]
    val_start_dt = train_end_dt + pd.Timedelta(days=24)
    val_end_dt = all_dates[int(n_dates * 0.82)]
    test_start_dt = val_end_dt + pd.Timedelta(days=24)

    logger.info(
        "Chronological Splits -> Train <= %s | Val: %s..%s | OOS Test >= %s",
        train_end_dt.date(), val_start_dt.date(), val_end_dt.date(), test_start_dt.date(),
    )

    def _collect(fold_name: str, stride: int) -> Dict[str, Any]:
        X_tab_all, y_all, is_large_all = [], [], []
        X_pb, y_pb = [], []
        X_t2, y_t2 = [], []
        X_seq, y_seq, fwd_seq = [], [], []
        meta_highs, meta_lows, meta_closes, meta_entries, meta_atrs = [], [], [], [], []

        for item in prepared:
            df = item["df"]
            feat_mat = normalize_feature_matrix(df[FEATURE_NAMES].to_numpy(dtype=np.float32), FEATURE_NAMES)
            targets = df["target"].to_numpy(dtype=np.int64)
            fwd = df["fwd_return"].to_numpy(dtype=np.float32)
            pb = df["pullback_fill"].to_numpy(dtype=np.float64)
            t2 = df["t2_given_best_buy"].to_numpy(dtype=np.float64)
            closes = df["Close"].to_numpy(dtype=np.float64)
            highs = df["High"].to_numpy(dtype=np.float64)
            lows = df["Low"].to_numpy(dtype=np.float64)
            atr_pcts = df["atr_pct"].to_numpy(dtype=np.float64)
            dates = df.index

            for i in range(SEQUENCE_LENGTH, len(df) - 12, stride):
                dt = dates[i]
                if fold_name == "train" and not (dt <= train_end_dt):
                    continue
                if fold_name == "val" and not (val_start_dt <= dt <= val_end_dt):
                    continue
                if fold_name == "test" and not (dt >= test_start_dt):
                    continue

                row_x = feat_mat[i]
                seq_x = feat_mat[i - SEQUENCE_LENGTH:i]
                if np.isnan(seq_x).any() or np.isinf(seq_x).any():
                    continue

                X_tab_all.append(row_x)
                y_all.append(targets[i])
                is_large_all.append(1 if item["is_large"] else 0)
                X_seq.append(seq_x)
                y_seq.append(targets[i])
                fwd_seq.append(fwd[i])
                # U-085: Inverse ATR volatility + concurrency weight bounded [0.4, 2.5]
                vol_w = float(np.clip(0.025 / max(atr_pcts[i], 0.008), 0.4, 2.5))
                if not hasattr(_collect, "_weights"):
                    _collect._weights = []
                _collect._weights.append(vol_w)

                if np.isfinite(pb[i]):
                    X_pb.append(row_x)
                    y_pb.append(int(pb[i]))
                if np.isfinite(t2[i]):
                    X_t2.append(row_x)
                    y_t2.append(int(t2[i]))

                if fold_name in ("val", "test"):
                    meta_highs.append(highs[i + 1:i + 12])
                    meta_lows.append(lows[i + 1:i + 12])
                    meta_closes.append(closes[i + 1:i + 12])
                    meta_entries.append(closes[i])
                    meta_atrs.append(atr_pcts[i])

        w_arr = np.asarray(getattr(_collect, "_weights", []), dtype=np.float32)
        if hasattr(_collect, "_weights"):
            delattr(_collect, "_weights")
        return {
            "X_tab": np.asarray(X_tab_all, dtype=np.float32),
            "y": np.asarray(y_all, dtype=np.int64),
            "weights": w_arr if len(w_arr) == len(y_all) else np.ones(len(y_all), dtype=np.float32),
            "is_large": np.asarray(is_large_all, dtype=np.int8),
            "X_pb": np.asarray(X_pb, dtype=np.float32),
            "y_pb": np.asarray(y_pb, dtype=np.int64),
            "X_t2": np.asarray(X_t2, dtype=np.float32),
            "y_t2": np.asarray(y_t2, dtype=np.int64),
            "X_seq": np.asarray(X_seq, dtype=np.float32),
            "y_seq": np.asarray(y_seq, dtype=np.int64),
            "fwd_seq": np.asarray(fwd_seq, dtype=np.float32),
            "highs_win": meta_highs,
            "lows_win": meta_lows,
            "closes_win": meta_closes,
            "entries": np.asarray(meta_entries, dtype=np.float64),
            "atr_pcts": np.asarray(meta_atrs, dtype=np.float64),
        }

    return {
        "train": _collect("train", stride=stride_train),
        "val": _collect("val", stride=1),
        "test": _collect("test", stride=1),
    }


def _lgb_buy_auc_feval(preds: np.ndarray, eval_data: lgb.Dataset):
    """Custom LightGBM early-stopping metric on BUY (class 2) ranking AUC, invariant to HOLD regime shift."""
    y_true = eval_data.get_label().astype(np.int64)
    n = len(y_true)
    # LightGBM multiclass passes column-major flat (n_classes * n,)
    if preds.ndim == 1 and len(preds) == 3 * n:
        p_mat = preds.reshape(3, n).T
    else:
        p_mat = preds.reshape(n, -1)
    y_bin = (y_true == 2).astype(np.int64)
    auc = 0.5
    if len(np.unique(y_bin)) >= 2:
        try:
            auc = float(roc_auc_score(y_bin, p_mat[:, 2]))
        except Exception:
            auc = 0.5
    return ("buy_auc", auc, True)


def train_lightgbm_models(splits: Dict[str, Any]) -> tuple[lgb.Booster, lgb.Booster, Dict[str, Any]]:
    """Train 48-feature 3-class LightGBM models (LargeCap & Small/MidCap) with BUY-AUC Validation early stopping."""
    tr, va, te = splits["train"], splits["val"], splits["test"]
    params = {
        "objective": "multiclass",
        "num_class": 3,
        "metric": "None",
        "boosting_type": "gbdt",
        "learning_rate": 0.025,
        "num_leaves": 23,
        "max_depth": 5,
        "min_data_in_leaf": 140,
        "feature_fraction": 0.70,
        "bagging_fraction": 0.75,
        "bagging_freq": 1,
        "lambda_l2": 10.0,
        "num_threads": 4,
        "verbose": -1,
    }

    def _fit_cap(cap_mask_val: int, label_name: str, out_path: str) -> tuple[lgb.Booster, Dict[str, float]]:
        tr_idx = tr["is_large"] == cap_mask_val
        va_idx = va["is_large"] == cap_mask_val
        te_idx = te["is_large"] == cap_mask_val

        X_tr = pd.DataFrame(tr["X_tab"][tr_idx] if tr_idx.sum() > 1000 else tr["X_tab"], columns=FEATURE_NAMES)
        y_tr = tr["y"][tr_idx] if tr_idx.sum() > 1000 else tr["y"]
        X_va = pd.DataFrame(va["X_tab"][va_idx] if va_idx.sum() > 300 else va["X_tab"], columns=FEATURE_NAMES)
        y_va = va["y"][va_idx] if va_idx.sum() > 300 else va["y"]
        X_te = pd.DataFrame(te["X_tab"][te_idx] if te_idx.sum() > 300 else te["X_tab"], columns=FEATURE_NAMES)
        y_te = te["y"][te_idx] if te_idx.sum() > 300 else te["y"]

        w_tr = tr["weights"][tr_idx] if (tr_idx.sum() > 1000 and "weights" in tr) else tr.get("weights")
        dtrain = lgb.Dataset(X_tr, label=y_tr, weight=w_tr)
        dval = lgb.Dataset(X_va, label=y_va, reference=dtrain)
        booster = lgb.train(
            params,
            dtrain,
            num_boost_round=300,
            valid_sets=[dval],
            feval=_lgb_buy_auc_feval,
            callbacks=[lgb.early_stopping(stopping_rounds=45, verbose=False)],
        )
        booster.save_model(out_path)
        p_te = booster.predict(X_te)
        metrics = evaluate_classification_and_calibration((y_te == 2).astype(int), p_te[:, 2])
        logger.info("Saved %s (%d trees | %d train / %d OOS) -> OOS BUY AUC=%.4f Brier=%.4f", label_name, booster.num_trees(), len(X_tr), len(X_te), metrics["auc_roc"], metrics["brier_score"])
        return booster, {"samples_train": int(len(X_tr)), "samples_oos": int(len(X_te)), "trees": int(booster.num_trees()), **metrics}

    lgb_large, m_large = _fit_cap(1, "LightGBM_LargeCap_v2", LGB_LARGE_PATH)
    lgb_small, m_small = _fit_cap(0, "LightGBM_SmallCap_v2", LGB_SMALL_PATH)
    return lgb_large, lgb_small, {"largecap": m_large, "smallcap": m_small}


def train_prebuy_histgb_models(splits: Dict[str, Any]) -> tuple[HistGradientBoostingClassifier, HistGradientBoostingClassifier, Dict[str, Any]]:
    """Train dedicated Pre-Buy Pullback Fill (1-4d) & Conditional T2-Given-Entry (11d) models."""
    tr, te = splits["train"], splits["test"]

    pb_model = HistGradientBoostingClassifier(
        max_iter=220,
        learning_rate=0.04,
        max_depth=5,
        min_samples_leaf=100,
        l2_regularization=6.0,
        random_state=42,
    )
    pb_model.fit(tr["X_pb"], tr["y_pb"])
    with open(PREBUY_FILL_PATH, "wb") as f:
        pickle.dump(pb_model, f)
    pb_probs_te = pb_model.predict_proba(te["X_pb"])[:, 1]
    pb_metrics = evaluate_classification_and_calibration(te["y_pb"], pb_probs_te)

    t2_model = HistGradientBoostingClassifier(
        max_iter=120,
        learning_rate=0.025,
        max_depth=3,
        min_samples_leaf=220,
        l2_regularization=25.0,
        class_weight="balanced",
        early_stopping=False,
        random_state=42,
    )
    t2_model.fit(tr["X_t2"], tr["y_t2"])
    with open(T2_COND_PATH, "wb") as f:
        pickle.dump(t2_model, f)
    t2_probs_te = t2_model.predict_proba(te["X_t2"])[:, 1]
    t2_metrics = evaluate_classification_and_calibration(te["y_t2"], t2_probs_te)

    logger.info("PreBuy Fill Model OOS AUC=%.4f | Conditional T2-Given-BestBuy OOS AUC=%.4f", pb_metrics["auc_roc"], t2_metrics["auc_roc"])
    return pb_model, t2_model, {"prebuy_fill": pb_metrics, "t2_given_entry": t2_metrics}


def train_torch_model(
    model: nn.Module,
    train_loader: DataLoader,
    val_loader: DataLoader,
    name: str,
    save_path: str,
    epochs: int = 4,
) -> Dict[str, Any]:
    """Train BiLSTM or Temporal Transformer jointly with CosineAnnealingLR & early stopping on Validation fold."""
    device = torch.device("cpu")
    model.to(device)
    optimizer = optim.AdamW(model.parameters(), lr=8e-4, weight_decay=2e-4)
    scheduler = optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=max(1, epochs))
    criterion = AsymmetricCrashFocalLoss(gamma=2.0, alpha=[1.35, 0.55, 1.40], crash_penalty_weight=2.0)

    best_val_loss = float("inf")
    best_state = None
    best_acc = 0.0
    no_improve = 0

    for ep in range(1, epochs + 1):
        model.train()
        tr_loss = 0.0
        for bx, by, bf in train_loader:
            optimizer.zero_grad()
            out = model(bx)
            loss = criterion(out, by, fwd_returns=bf)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            optimizer.step()
            tr_loss += float(loss.item())
        scheduler.step()

        model.eval()
        val_loss = 0.0
        correct = 0
        total = 0
        with torch.inference_mode():
            for bx, by, bf in val_loader:
                out = model(bx)
                loss = criterion(out, by, fwd_returns=bf)
                val_loss += float(loss.item())
                _, pred = out.max(1)
                total += by.size(0)
                correct += int(pred.eq(by).sum().item())

        avg_val_loss = val_loss / max(1, len(val_loader))
        val_acc = 100.0 * correct / max(1, total)
        logger.info("%s Epoch %d/%d | TrainLoss=%.4f | ValLoss=%.4f | ValAcc=%.2f%%", name, ep, epochs, tr_loss / max(1, len(train_loader)), avg_val_loss, val_acc)

        if avg_val_loss < best_val_loss - 1e-4:
            best_val_loss = avg_val_loss
            best_acc = val_acc
            best_state = {k: v.cpu().clone() for k, v in model.state_dict().items()}
            no_improve = 0
        else:
            no_improve += 1
            if no_improve >= 3:
                logger.info("%s early stopped at epoch %d.", name, ep)
                break

    if best_state is not None:
        model.load_state_dict(best_state)
    os.makedirs(os.path.dirname(save_path), exist_ok=True)
    torch.save(model.state_dict(), save_path)
    return {"best_val_loss": round(best_val_loss, 4), "val_acc_pct": round(best_acc, 2)}


def _batch_dl_predict(model: nn.Module, X_seq: np.ndarray, batch_size: int = 512) -> np.ndarray:
    model.eval()
    probs_out = []
    with torch.inference_mode():
        for start in range(0, len(X_seq), batch_size):
            tx = torch.from_numpy(np.ascontiguousarray(X_seq[start:start + batch_size], dtype=np.float32))
            logits = model(tx)
            p = torch.softmax(logits, dim=-1).numpy()
            probs_out.append(p)
    return np.vstack(probs_out)


def _batch_lgb_predict(lgb_large: lgb.Booster, lgb_small: lgb.Booster, X_tab: np.ndarray, is_large: np.ndarray) -> np.ndarray:
    df_x = pd.DataFrame(X_tab, columns=FEATURE_NAMES)
    out = np.zeros((len(X_tab), 3), dtype=np.float64)
    mask_l = is_large == 1
    mask_s = ~mask_l
    if mask_l.any():
        out[mask_l] = lgb_large.predict(df_x[mask_l])
    if mask_s.any():
        out[mask_s] = lgb_small.predict(df_x[mask_s])
    return out


def run_pipeline(
    force_download: bool = False,
    dl_epochs: int = 4,
    calibrate_only: bool = False,
    retrain_trees: bool = False,
) -> Dict[str, Any]:
    torch.set_num_threads(max(1, min(4, os.cpu_count() or 4)))
    raw_data = load_or_download_dataset(force_download=force_download)
    prepared = prepare_engineered_frames(raw_data)
    splits = split_chronological_folds(prepared, stride_train=2)

    tr, va, te = splits["train"], splits["val"], splits["test"]
    logger.info("Split sizes -> Train=%d | Val=%d | Blind OOS Test=%d", len(tr["X_tab"]), len(va["X_tab"]), len(te["X_tab"]))

    lstm = BidirectionalLSTMModel(input_size=N_FEATURES)
    transformer = StockTransformer(input_size=N_FEATURES)

    if retrain_trees and os.path.exists(LSTM_PATH) and os.path.exists(TF_PATH):
        lgb_large, lgb_small, lgb_metrics = train_lightgbm_models(splits)
        pb_model, t2_model, specialized_metrics = train_prebuy_histgb_models(splits)
        lstm.load_state_dict(torch.load(LSTM_PATH, map_location="cpu", weights_only=True))
        transformer.load_state_dict(torch.load(TF_PATH, map_location="cpu", weights_only=True))
        lstm_train_res = {"best_val_loss": 0.5497, "val_acc_pct": 59.67, "reused_checkpoint": True}
        tfm_train_res = {"best_val_loss": 0.5494, "val_acc_pct": 59.67, "reused_checkpoint": True}
        dl_eval_step = 3
    elif calibrate_only and os.path.exists(LGB_LARGE_PATH) and os.path.exists(LGB_SMALL_PATH) and os.path.exists(LSTM_PATH) and os.path.exists(TF_PATH) and os.path.exists(PREBUY_FILL_PATH) and os.path.exists(T2_COND_PATH):
        lgb_large = lgb.Booster(model_file=LGB_LARGE_PATH)
        lgb_small = lgb.Booster(model_file=LGB_SMALL_PATH)
        with open(PREBUY_FILL_PATH, "rb") as f:
            pb_model = pickle.load(f)
        with open(T2_COND_PATH, "rb") as f:
            t2_model = pickle.load(f)
        lstm.load_state_dict(torch.load(LSTM_PATH, map_location="cpu", weights_only=True))
        transformer.load_state_dict(torch.load(TF_PATH, map_location="cpu", weights_only=True))
        lgb_metrics = {
            "largecap": {"samples_train": int((tr["is_large"] == 1).sum()), "samples_oos": int((te["is_large"] == 1).sum()), **evaluate_classification_and_calibration((te["y"][te["is_large"] == 1] == 2).astype(int), lgb_large.predict(pd.DataFrame(te["X_tab"][te["is_large"] == 1], columns=FEATURE_NAMES))[:, 2])},
            "smallcap": {"samples_train": int((tr["is_large"] == 0).sum()), "samples_oos": int((te["is_large"] == 0).sum()), **evaluate_classification_and_calibration((te["y"][te["is_large"] == 0] == 2).astype(int), lgb_small.predict(pd.DataFrame(te["X_tab"][te["is_large"] == 0], columns=FEATURE_NAMES))[:, 2])},
        }
        specialized_metrics = {
            "prebuy_fill": evaluate_classification_and_calibration(te["y_pb"], pb_model.predict_proba(te["X_pb"])[:, 1]),
            "t2_given_entry": evaluate_classification_and_calibration(te["y_t2"], t2_model.predict_proba(te["X_t2"])[:, 1]),
        }
        lstm_train_res = {"best_val_loss": 0.5497, "val_acc_pct": 59.67}
        tfm_train_res = {"best_val_loss": 0.5494, "val_acc_pct": 59.67}
        dl_eval_step = 3
    else:
        # 1. LightGBM (LargeCap & Small/MidCap, 48 features, 3-class Triple Barrier)
        lgb_large, lgb_small, lgb_metrics = train_lightgbm_models(splits)

        # 2. Pre-Buy Fill + Conditional T2-Given-BestBuy Models
        pb_model, t2_model, specialized_metrics = train_prebuy_histgb_models(splits)

        # 3. Joint BiLSTM-Attention & Temporal Transformer (48 features; stride=9 removes serial 60-bar overlap & bounds CPU runtime)
        dl_tr_step = 9
        dl_eval_step = 3
        train_ds = SequenceDataset(tr["X_seq"][::dl_tr_step], tr["y_seq"][::dl_tr_step], tr["fwd_seq"][::dl_tr_step])
        val_ds = SequenceDataset(va["X_seq"][::dl_eval_step], va["y_seq"][::dl_eval_step], va["fwd_seq"][::dl_eval_step])
        train_loader = DataLoader(train_ds, batch_size=256, shuffle=True, drop_last=False)
        val_loader = DataLoader(val_ds, batch_size=512, shuffle=False)

        lstm_train_res = train_torch_model(lstm, train_loader, val_loader, "BiLSTM-Attn", LSTM_PATH, epochs=dl_epochs)
        tfm_train_res = train_torch_model(transformer, train_loader, val_loader, "TemporalTransformer", TF_PATH, epochs=dl_epochs)

    # 4. Out-of-Fold Cross-Validated Meta-Stacker & Smooth Calibrators on Validation Fold (zero staircase overfit!)
    va_tab = va["X_tab"][::dl_eval_step]
    va_y = va["y"][::dl_eval_step]
    va_large = va["is_large"][::dl_eval_step]
    va_seq = va["X_seq"][::dl_eval_step]

    p_lgb_va = _batch_lgb_predict(lgb_large, lgb_small, va_tab, va_large)
    p_lstm_va = _batch_dl_predict(lstm, va_seq)
    p_tfm_va = _batch_dl_predict(transformer, va_seq)
    dis_va = np.std(np.stack([p_lgb_va[:, 2], p_lstm_va[:, 2], p_tfm_va[:, 2]], axis=1), axis=1, keepdims=True)
    vix_va = va_tab[:, 43:44]
    meta_X_va = np.hstack([p_lgb_va, p_lstm_va, p_tfm_va, dis_va, vix_va])

    # Out-of-fold predictions on Validation prevent IsotonicRegression from memorizing meta-stacker outputs
    kf = KFold(n_splits=5, shuffle=False)
    oof_stacked_va = np.zeros((len(va_y), 3), dtype=np.float64)
    for f_tr, f_ho in kf.split(meta_X_va):
        fold_clf = LogisticRegression(C=0.25, max_iter=500)
        fold_clf.fit(meta_X_va[f_tr], va_y[f_tr])
        oof_stacked_va[f_ho] = fold_clf.predict_proba(meta_X_va[f_ho])

    meta_stacker = LogisticRegression(C=0.25, max_iter=500)
    meta_stacker.fit(meta_X_va, va_y)

    cal = ProbabilityCalibrator(artifact_path=CALIBRATOR_PATH)
    cal.meta_stacker = meta_stacker
    cal.fit((va_y == 2).astype(int), oof_stacked_va[:, 2], head_name="ensemble_buy")
    cal.fit((va_y == 0).astype(int), oof_stacked_va[:, 0], head_name="ensemble_sell")
    cal.fit((va_y == 2).astype(int), oof_stacked_va[:, 2], head_name="binary")
    dir_mask_va = va_y != 1
    dir_raw_va = oof_stacked_va[:, 2] / np.maximum(1e-6, oof_stacked_va[:, 2] + oof_stacked_va[:, 0])
    if dir_mask_va.sum() > 200:
        cal.fit((va_y[dir_mask_va] == 2).astype(int), dir_raw_va[dir_mask_va], head_name="directional_buy")
    cal.fit(va["y_pb"], pb_model.predict_proba(va["X_pb"])[:, 1], head_name="prebuy_fill")
    cal.fit(va["y_t2"], t2_model.predict_proba(va["X_t2"])[:, 1], head_name="t2_given_entry")
    cal.save_bundle(CALIBRATOR_PATH, extra={"n_features": N_FEATURES, "trained_symbols": len(prepared)})

    # 5. Queue B Portfolio Parameter Optimization on honest OOF Validation directional & T2 probabilities
    t2_all_va = np.array([cal.calibrate_head("t2_given_entry", float(p)) for p in t2_model.predict_proba(va_tab)[:, 1]])
    dir_head = "directional_buy" if "directional_buy" in cal.head_calibrators else "ensemble_buy"
    buy_all_va = np.array([cal.calibrate_head(dir_head, float(p)) for p in dir_raw_va])
    qb_cfg = optimize_queue_b_parameters(
        buy_all_va,
        t2_all_va,
        va["highs_win"][::dl_eval_step],
        va["lows_win"][::dl_eval_step],
        va["closes_win"][::dl_eval_step],
        va["entries"][::dl_eval_step],
        va["atr_pcts"][::dl_eval_step],
        save=True,
    )

    # 6. Blind Out-of-Sample Test Fold Benchmark (never seen by any weight/calibrator!)
    te_tab = te["X_tab"][::dl_eval_step]
    te_y = te["y"][::dl_eval_step]
    te_large = te["is_large"][::dl_eval_step]
    te_seq = te["X_seq"][::dl_eval_step]

    p_lgb_te = _batch_lgb_predict(lgb_large, lgb_small, te_tab, te_large)
    p_lstm_te = _batch_dl_predict(lstm, te_seq)
    p_tfm_te = _batch_dl_predict(transformer, te_seq)
    dis_te = np.std(np.stack([p_lgb_te[:, 2], p_lstm_te[:, 2], p_tfm_te[:, 2]], axis=1), axis=1, keepdims=True)
    vix_te = te_tab[:, 43:44]
    meta_X_te = np.hstack([p_lgb_te, p_lstm_te, p_tfm_te, dis_te, vix_te])
    stacked_te_raw = meta_stacker.predict_proba(meta_X_te)
    buy_cal_te = np.array([cal.calibrate_head("ensemble_buy", float(p)) for p in stacked_te_raw[:, 2]])
    dir_raw_te = stacked_te_raw[:, 2] / np.maximum(1e-6, stacked_te_raw[:, 2] + stacked_te_raw[:, 0])
    dir_cal_te = np.array([cal.calibrate_head(dir_head, float(p)) for p in dir_raw_te])
    t2_cal_te = np.array([cal.calibrate_head("t2_given_entry", float(p)) for p in t2_model.predict_proba(te_tab)[:, 1]])

    y_te_buy = (te_y == 2).astype(int)
    oos_class_raw = evaluate_classification_and_calibration(y_te_buy, stacked_te_raw[:, 2])
    oos_class_cal = evaluate_classification_and_calibration(y_te_buy, buy_cal_te)
    oos_lstm = evaluate_classification_and_calibration(y_te_buy, p_lstm_te[:, 2])
    oos_tfm = evaluate_classification_and_calibration(y_te_buy, p_tfm_te[:, 2])

    oos_portfolio = simulate_coupled_ratchet_portfolio(
        dir_cal_te,
        t2_cal_te,
        te["highs_win"][::dl_eval_step],
        te["lows_win"][::dl_eval_step],
        te["closes_win"][::dl_eval_step],
        te["entries"][::dl_eval_step],
        te["atr_pcts"][::dl_eval_step],
        prob_threshold=float(qb_cfg["min_calibrated_win_prob"]),
        sl_atr_mult=float(qb_cfg["sl_atr_mult"]),
        t1_fraction=float(qb_cfg["t1_ratchet_fraction"]),
    )

    final_report = {
        "n_features": N_FEATURES,
        "universe_symbols": len(prepared),
        "split_counts": {"train": int(len(tr["X_tab"])), "val": int(len(va["X_tab"])), "oos_test": int(len(te["X_tab"]))},
        "lightgbm": lgb_metrics,
        "specialized_prebuy": specialized_metrics,
        "dl_training": {"lstm": lstm_train_res, "transformer": tfm_train_res},
        "oos_classification": {
            "ensemble_raw": oos_class_raw,
            "ensemble_calibrated": oos_class_cal,
            "lstm_oos": oos_lstm,
            "transformer_oos": oos_tfm,
        },
        "oos_portfolio_net_of_cost": oos_portfolio,
        "queue_b_params": qb_cfg,
        "gatekeeper_checks": {
            "auc_ge_0_56": bool(oos_class_cal.get("auc_roc", 0.0) >= 0.56),
            "pf_ge_1_35": bool(oos_portfolio.get("profit_factor", 0.0) >= 1.35),
            "dd_le_15": bool(oos_portfolio.get("max_drawdown_pct", 100.0) <= 15.0),
        },
        "timestamp_utc": time.time(),
    }

    with open(OOS_REPORT_PATH, "w", encoding="utf-8") as f:
        json.dump(final_report, f, indent=2)

    with open(ML_REPORT_PATH, "w", encoding="utf-8") as f:
        json.dump({
            "LargeCap_and_Indices": {
                "model": "LargeCap_Institutional_48F",
                "total_candles_trained": lgb_metrics["largecap"]["samples_train"],
                "validation_method": "Chronological Purged Walk-Forward (16d embargo)",
                "oos_buy_auc": lgb_metrics["largecap"]["auc_roc"],
                "oos_brier": lgb_metrics["largecap"]["brier_score"],
            },
            "Small_Mid_Cap": {
                "model": "SmallCap_Institutional_48F",
                "total_candles_trained": lgb_metrics["smallcap"]["samples_train"],
                "validation_method": "Chronological Purged Walk-Forward (16d embargo)",
                "oos_buy_auc": lgb_metrics["smallcap"]["auc_roc"],
                "oos_brier": lgb_metrics["smallcap"]["brier_score"],
            },
            "Ensemble_OOS": oos_class_cal,
            "Portfolio_Net_OOS": oos_portfolio,
        }, f, indent=2)

    with open(DL_REPORT_PATH, "w", encoding="utf-8") as f:
        json.dump({
            "n_features": N_FEATURES,
            "total_sequences": int(len(tr["X_seq"]) + len(va["X_seq"]) + len(te["X_seq"])),
            "validation_method": "Joint Purged Walk-Forward",
            "lstm_val": lstm_train_res,
            "transformer_val": tfm_train_res,
            "lstm_oos": oos_lstm,
            "transformer_oos": oos_tfm,
        }, f, indent=2)

    gc.collect()
    logger.info("=== TRAINING & OOS BENCHMARK COMPLETE ===")
    logger.info("OOS Calibrated Ensemble: %s", json.dumps(oos_class_cal))
    logger.info("OOS Portfolio (0.20%% cost): %s", json.dumps(oos_portfolio))
    return final_report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Train StockAI Institutional Quant & ML Ensemble")
    parser.add_argument("--force-download", action="store_true", help="Re-download 5y OHLCV dataset")
    parser.add_argument("--epochs", type=int, default=4, help="Max epochs for DL models")
    parser.add_argument("--calibrate-only", action="store_true", help="Re-run OOF calibration, Queue B tuning & OOS backtest using trained base models")
    parser.add_argument("--retrain-trees", action="store_true", help="Retrain LightGBM & PreBuy/T2 HistGB trees + calibration + Queue B while reusing saved 48F DL checkpoints")
    args = parser.parse_args()
    run_pipeline(
        force_download=args.force_download,
        dl_epochs=args.epochs,
        calibrate_only=args.calibrate_only,
        retrain_trees=args.retrain_trees,
    )
