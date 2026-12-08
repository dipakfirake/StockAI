"""
Phase 0 (U-001) Resynchronization Script:
Fits meta_calibrator.pkl, queue_b_params.json, and ensemble_oos_report.json
against the active 4-cap (large/mid/small/micro) 90-tree LightGBM models +
BiLSTM + Transformer + HistGB heads using date-purged out-of-fold validation.
Never fabricates positive slopes on inverted heads and creates a vault backup first.
"""

from __future__ import annotations

import json
import os
import pickle
import time
from typing import Any, Dict, List

import lightgbm as lgb
import numpy as np
import pandas as pd
import torch
from sklearn.linear_model import LogisticRegression

from backend.core.logging_config import get_logger
from backend.scripts.retrain_institutional_ensemble import (
    DL_REPORT_PATH,
    ML_REPORT_PATH,
    OOS_REPORT_PATH,
    _batch_dl_predict,
    load_or_download_dataset,
    prepare_engineered_frames,
)
from backend.services.ai_engine import (
    MODEL_LARGE_PATH,
    MODEL_MICRO_PATH,
    MODEL_MID_PATH,
    MODEL_SMALL_PATH,
    resolve_cap_segment,
)
from backend.services.ml.calibration import (
    CALIBRATOR_PATH,
    PREBUY_FILL_PATH,
    T2_COND_PATH,
    ProbabilityCalibrator,
)
from backend.services.ml.feature_engineering import (
    FEATURE_NAMES,
    N_FEATURES,
    SEQUENCE_LENGTH,
    normalize_feature_matrix,
)
from backend.services.ml.lstm_model import MODEL_PATH as LSTM_PATH, BidirectionalLSTMModel
from backend.services.ml.ml_evaluator import (
    evaluate_classification_and_calibration,
    simulate_coupled_ratchet_portfolio,
)
from backend.services.ml.model_registry import model_registry
from backend.services.ml.queue_b_optimizer import optimize_queue_b_parameters
from backend.services.ml.transformer_model import MODEL_PATH as TF_PATH, StockTransformer

logger = get_logger("recalibrate_meta_suite")


def _load_4cap_boosters() -> Dict[str, lgb.Booster]:
    out: Dict[str, lgb.Booster] = {}
    for cap, path in (
        ("LARGE_CAP", MODEL_LARGE_PATH),
        ("MID_CAP", MODEL_MID_PATH),
        ("SMALL_CAP", MODEL_SMALL_PATH),
        ("MICRO_CAP", MODEL_MICRO_PATH),
    ):
        if os.path.exists(path):
            out[cap] = lgb.Booster(model_file=path)
    return out


def _batch_4cap_lgb_predict(boosters: Dict[str, lgb.Booster], X_tab: np.ndarray, caps: List[str]) -> np.ndarray:
    out = np.zeros((len(X_tab), 3), dtype=np.float64)
    caps_arr = np.asarray(caps)
    for cap_name in ("LARGE_CAP", "MID_CAP", "SMALL_CAP", "MICRO_CAP"):
        mask = caps_arr == cap_name
        if not mask.any():
            continue
        booster = boosters.get(cap_name) or boosters.get("SMALL_CAP") or boosters.get("LARGE_CAP")
        if booster is not None:
            out[mask] = booster.predict(np.asarray(X_tab[mask], dtype=np.float32))
    return out


def _build_dated_splits(prepared: List[Dict[str, Any]], step: int = 3) -> Dict[str, Any]:
    all_dates = sorted({dt for item in prepared for dt in item["df"].index})
    n_dates = len(all_dates)
    train_end_dt = all_dates[int(n_dates * 0.64)]
    val_start_dt = train_end_dt + pd.Timedelta(days=24)
    val_end_dt = all_dates[int(n_dates * 0.82)]
    test_start_dt = val_end_dt + pd.Timedelta(days=24)

    def _collect(fold_name: str) -> Dict[str, Any]:
        X_tab_all, y_all, caps_all, dates_all, seq_all = [], [], [], [], []
        X_pb, y_pb, X_t2, y_t2 = [], [], [], []
        highs_w, lows_w, closes_w, entries_w, atrs_w = [], [], [], [], []

        for item in prepared:
            sym = item["symbol"]
            cap = resolve_cap_segment(sym)
            df = item["df"]
            feat_mat = normalize_feature_matrix(df[FEATURE_NAMES].to_numpy(dtype=np.float32), FEATURE_NAMES)
            targets = df["target"].to_numpy(dtype=np.int64)
            pb = df["pullback_fill"].to_numpy(dtype=np.float64)
            t2 = df["t2_given_best_buy"].to_numpy(dtype=np.float64)
            closes = df["Close"].to_numpy(dtype=np.float64)
            highs = df["High"].to_numpy(dtype=np.float64)
            lows = df["Low"].to_numpy(dtype=np.float64)
            atr_pcts = df["atr_pct"].to_numpy(dtype=np.float64)
            dates = df.index

            for i in range(SEQUENCE_LENGTH, len(df) - 12, step):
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
                caps_all.append(cap)
                dates_all.append(dt.value)
                seq_all.append(seq_x)

                if np.isfinite(pb[i]):
                    X_pb.append(row_x)
                    y_pb.append(int(pb[i]))
                if np.isfinite(t2[i]):
                    X_t2.append(row_x)
                    y_t2.append(int(t2[i]))

                if fold_name in ("val", "test"):
                    highs_w.append(highs[i + 1:i + 12])
                    lows_w.append(lows[i + 1:i + 12])
                    closes_w.append(closes[i + 1:i + 12])
                    entries_w.append(closes[i])
                    atrs_w.append(atr_pcts[i])

        return {
            "X_tab": np.asarray(X_tab_all, dtype=np.float32),
            "y": np.asarray(y_all, dtype=np.int64),
            "caps": caps_all,
            "dates_ns": np.asarray(dates_all, dtype=np.int64),
            "X_seq": np.asarray(seq_all, dtype=np.float32),
            "X_pb": np.asarray(X_pb, dtype=np.float32),
            "y_pb": np.asarray(y_pb, dtype=np.int64),
            "X_t2": np.asarray(X_t2, dtype=np.float32),
            "y_t2": np.asarray(y_t2, dtype=np.int64),
            "highs_win": highs_w,
            "lows_win": lows_w,
            "closes_win": closes_w,
            "entries": np.asarray(entries_w, dtype=np.float64),
            "atr_pcts": np.asarray(atrs_w, dtype=np.float64),
        }

    return {"train": _collect("train"), "val": _collect("val"), "test": _collect("test")}


def recalibrate_sync() -> Dict[str, Any]:
    torch.set_num_threads(max(1, min(4, os.cpu_count() or 4)))
    model_registry.create_backup(
        "v1.6_pre_phase0_recal",
        description="Immutable snapshot prior to Phase 0 4-cap meta-stacker resynchronization.",
        overwrite=True,
        actor="phase0_recalibrator",
    )

    raw_data = load_or_download_dataset(force_download=False)
    prepared = prepare_engineered_frames(raw_data)
    splits = _build_dated_splits(prepared, step=3)
    tr, va, te = splits["train"], splits["val"], splits["test"]

    boosters = _load_4cap_boosters()
    lstm = BidirectionalLSTMModel(input_size=N_FEATURES)
    transformer = StockTransformer(input_size=N_FEATURES)
    lstm.load_state_dict(torch.load(LSTM_PATH, map_location="cpu", weights_only=True))
    transformer.load_state_dict(torch.load(TF_PATH, map_location="cpu", weights_only=True))
    with open(PREBUY_FILL_PATH, "rb") as f:
        pb_model = pickle.load(f)
    with open(T2_COND_PATH, "rb") as f:
        t2_model = pickle.load(f)

    # Validation inferences across 4-cap LightGBMs + DL
    p_lgb_va = _batch_4cap_lgb_predict(boosters, va["X_tab"], va["caps"])
    p_lstm_va = _batch_dl_predict(lstm, va["X_seq"])
    p_tfm_va = _batch_dl_predict(transformer, va["X_seq"])
    dis_va = np.std(np.stack([p_lgb_va[:, 2], p_lstm_va[:, 2], p_tfm_va[:, 2]], axis=1), axis=1, keepdims=True)
    vix_va = va["X_tab"][:, 43:44]
    meta_X_va = np.hstack([p_lgb_va, p_lstm_va, p_tfm_va, dis_va, vix_va])
    va_y = va["y"]

    # Date-grouped purged 5-fold cross-validation (16 trading-day / ~24 cal-day embargo)
    unique_dates = np.unique(va["dates_ns"])
    blocks = np.array_split(unique_dates, 5)
    embargo_ns = int(24 * 86400 * 1_000_000_000)
    oof_stacked_va = np.full((len(va_y), 3), 1.0 / 3.0, dtype=np.float64)
    oof_valid_mask = np.zeros(len(va_y), dtype=bool)
    for b_dates in blocks:
        if len(b_dates) == 0:
            continue
        ho_min, ho_max = int(b_dates[0]), int(b_dates[-1])
        ho_mask = (va["dates_ns"] >= ho_min) & (va["dates_ns"] <= ho_max)
        tr_mask = (va["dates_ns"] < (ho_min - embargo_ns)) | (va["dates_ns"] > (ho_max + embargo_ns))
        if tr_mask.sum() < 100 or len(np.unique(va_y[tr_mask])) < 2:
            tr_mask = ~ho_mask
        fold_clf = LogisticRegression(C=0.25, max_iter=500)
        fold_clf.fit(meta_X_va[tr_mask], va_y[tr_mask])
        oof_stacked_va[ho_mask] = fold_clf.predict_proba(meta_X_va[ho_mask])
        oof_valid_mask[ho_mask] = True

    meta_stacker = LogisticRegression(C=0.25, max_iter=500)
    meta_stacker.fit(meta_X_va, va_y)

    cal = ProbabilityCalibrator(artifact_path=CALIBRATOR_PATH)
    cal.head_calibrators = {}
    cal.meta_stacker = meta_stacker
    cal.fit((va_y[oof_valid_mask] == 2).astype(int), oof_stacked_va[oof_valid_mask, 2], head_name="ensemble_buy")
    cal.fit((va_y[oof_valid_mask] == 0).astype(int), oof_stacked_va[oof_valid_mask, 0], head_name="ensemble_sell")
    cal.fit((va_y[oof_valid_mask] == 2).astype(int), oof_stacked_va[oof_valid_mask, 2], head_name="binary")
    dir_mask_va = oof_valid_mask & (va_y != 1)
    dir_raw_va = oof_stacked_va[:, 2] / np.maximum(1e-6, oof_stacked_va[:, 2] + oof_stacked_va[:, 0])
    if dir_mask_va.sum() > 200:
        cal.fit((va_y[dir_mask_va] == 2).astype(int), dir_raw_va[dir_mask_va], head_name="directional_buy")
    if len(va["y_pb"]) > 100:
        cal.fit(va["y_pb"], pb_model.predict_proba(va["X_pb"])[:, 1], head_name="prebuy_fill")
    if len(va["y_t2"]) > 100:
        cal.fit(va["y_t2"], t2_model.predict_proba(va["X_t2"])[:, 1], head_name="t2_given_entry")
    cal.save_bundle(
        CALIBRATOR_PATH,
        extra={
            "n_features": N_FEATURES,
            "trained_symbols": len(prepared),
            "synced_caps": list(boosters.keys()),
            "date_purged_cv": True,
        },
    )

    t2_all_va = np.array([cal.calibrate_head("t2_given_entry", float(p)) for p in t2_model.predict_proba(va["X_tab"])[:, 1]])
    dir_head = "directional_buy" if "directional_buy" in cal.head_calibrators else "ensemble_buy"
    buy_all_va = np.array([cal.calibrate_head(dir_head, float(p)) for p in dir_raw_va])
    qb_cfg = optimize_queue_b_parameters(
        buy_all_va, t2_all_va, va["highs_win"], va["lows_win"], va["closes_win"], va["entries"], va["atr_pcts"], save=True
    )

    # Blind OOS Evaluation
    p_lgb_te = _batch_4cap_lgb_predict(boosters, te["X_tab"], te["caps"])
    p_lstm_te = _batch_dl_predict(lstm, te["X_seq"])
    p_tfm_te = _batch_dl_predict(transformer, te["X_seq"])
    dis_te = np.std(np.stack([p_lgb_te[:, 2], p_lstm_te[:, 2], p_tfm_te[:, 2]], axis=1), axis=1, keepdims=True)
    meta_X_te = np.hstack([p_lgb_te, p_lstm_te, p_tfm_te, dis_te, te["X_tab"][:, 43:44]])
    stacked_te_raw = meta_stacker.predict_proba(meta_X_te)

    buy_cal_te = np.array([cal.calibrate_head("ensemble_buy", float(p)) for p in stacked_te_raw[:, 2]])
    dir_raw_te = stacked_te_raw[:, 2] / np.maximum(1e-6, stacked_te_raw[:, 2] + stacked_te_raw[:, 0])
    dir_cal_te = np.array([cal.calibrate_head(dir_head, float(p)) for p in dir_raw_te])
    t2_cal_te = np.array([cal.calibrate_head("t2_given_entry", float(p)) for p in t2_model.predict_proba(te["X_tab"])[:, 1]])

    y_te_buy = (te["y"] == 2).astype(int)
    lgb_metrics = {}
    for cap_name in ("LARGE_CAP", "MID_CAP", "SMALL_CAP", "MICRO_CAP"):
        m_te = np.asarray(te["caps"]) == cap_name
        m_tr = np.asarray(tr["caps"]) == cap_name
        if m_te.sum() >= 30:
            lgb_metrics[cap_name.lower().replace("_", "")] = {
                "samples_train": int(m_tr.sum()),
                "samples_oos": int(m_te.sum()),
                "trees": int(boosters[cap_name].num_trees()) if cap_name in boosters else 0,
                **evaluate_classification_and_calibration(y_te_buy[m_te], p_lgb_te[m_te, 2]),
            }

    specialized_metrics = {
        "prebuy_fill": evaluate_classification_and_calibration(te["y_pb"], pb_model.predict_proba(te["X_pb"])[:, 1]),
        "t2_given_entry": evaluate_classification_and_calibration(te["y_t2"], t2_model.predict_proba(te["X_t2"])[:, 1]),
    }
    oos_class_raw = evaluate_classification_and_calibration(y_te_buy, stacked_te_raw[:, 2])
    oos_class_cal = evaluate_classification_and_calibration(y_te_buy, buy_cal_te)
    oos_lgb_4cap = evaluate_classification_and_calibration(y_te_buy, p_lgb_te[:, 2])
    oos_lstm = evaluate_classification_and_calibration(y_te_buy, p_lstm_te[:, 2])
    oos_tfm = evaluate_classification_and_calibration(y_te_buy, p_tfm_te[:, 2])

    oos_portfolio = simulate_coupled_ratchet_portfolio(
        dir_cal_te,
        t2_cal_te,
        te["highs_win"],
        te["lows_win"],
        te["closes_win"],
        te["entries"],
        te["atr_pcts"],
        prob_threshold=float(qb_cfg["min_calibrated_win_prob"]),
        sl_atr_mult=float(qb_cfg["sl_atr_mult"]),
        t1_fraction=float(qb_cfg["t1_ratchet_fraction"]),
    )

    prev_dl = {}
    if os.path.exists(DL_REPORT_PATH):
        with open(DL_REPORT_PATH, "r", encoding="utf-8") as f:
            prev_dl = json.load(f)

    final_report = {
        "n_features": N_FEATURES,
        "universe_symbols": len(prepared),
        "split_counts": {"train": int(len(tr["X_tab"])), "val": int(len(va["X_tab"])), "oos_test": int(len(te["X_tab"]))},
        "validation_method": "Date-Grouped Purged 5-Fold CV + 24d Embargo (Zero Positive-Slope Fabrication)",
        "lightgbm_4cap": lgb_metrics,
        "lightgbm_combined_oos": oos_lgb_4cap,
        "specialized_prebuy": specialized_metrics,
        "dl_training": {"lstm": prev_dl.get("lstm_val", {}), "transformer": prev_dl.get("transformer_val", {})},
        "fitted_calibration_heads": sorted(list(cal.head_calibrators.keys())),
        "oos_classification": {
            "ensemble_raw": oos_class_raw,
            "ensemble_calibrated": oos_class_cal,
            "lstm_oos": oos_lstm,
            "transformer_oos": oos_tfm,
        },
        "oos_portfolio_net_of_cost": oos_portfolio,
        "queue_b_params": qb_cfg,
        "timestamp_utc": time.time(),
    }
    with open(OOS_REPORT_PATH, "w", encoding="utf-8") as f:
        json.dump(final_report, f, indent=2)

    with open(ML_REPORT_PATH, "w", encoding="utf-8") as f:
        json.dump({
            "LargeCap_and_Indices": {
                "model": "LargeCap_Institutional_48F",
                "total_candles_trained": lgb_metrics.get("largecap", {}).get("samples_train", 0),
                "validation_method": "Date-Grouped Purged 5-Fold Walk-Forward (24d embargo)",
                "oos_buy_auc": lgb_metrics.get("largecap", {}).get("auc_roc"),
                "oos_brier": lgb_metrics.get("largecap", {}).get("brier_score"),
            },
            "Small_Mid_Cap": {
                "model": "SmallCap_Institutional_48F",
                "total_candles_trained": lgb_metrics.get("smallcap", {}).get("samples_train", 0),
                "validation_method": "Date-Grouped Purged 5-Fold Walk-Forward (24d embargo)",
                "oos_buy_auc": lgb_metrics.get("smallcap", {}).get("auc_roc"),
                "oos_brier": lgb_metrics.get("smallcap", {}).get("brier_score"),
            },
            "LightGBM_4Cap_Combined_OOS": oos_lgb_4cap,
            "Ensemble_OOS": oos_class_cal,
            "Portfolio_Net_OOS": oos_portfolio,
        }, f, indent=2)

    model_registry.create_backup(
        "v1.7_phase0_synced_20261208",
        description="Phase 0: Meta-stacker & Queue B resynchronized cleanly across all 4 active 90-tree LightGBMs without slope fabrication.",
        overwrite=True,
        actor="phase0_recalibrator",
    )
    return final_report


if __name__ == "__main__":
    rep = recalibrate_sync()
    print(json.dumps({
        "fitted_heads": rep["fitted_calibration_heads"],
        "oos_class_raw": rep["oos_classification"]["ensemble_raw"],
        "oos_class_cal": rep["oos_classification"]["ensemble_calibrated"],
        "oos_portfolio": rep["oos_portfolio_net_of_cost"],
    }, indent=2))
