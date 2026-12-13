"""
AI scoring engine — Phase 12 (Ensemble: LightGBM + BiLSTM + Temporal Transformer).

Architecture:
  Primary:   Ensemble of LightGBM (tabular) + BiLSTM + Transformer (sequential)
  Fallback:  LightGBM-only when DL models not yet trained
  Emergency: Z-score math formula when no models loaded

Supports:
  - 3-class output (SELL / HOLD / BUY) — no more binary binary hack
  - 30 features (17 original + 13 new: Williams %R, MFI, OBV ratio, gaps, etc.)
  - SHAP explanations for LightGBM sub-model
  - Sequence-based DL inference when candles history is provided
"""

from __future__ import annotations
import math
import os
import threading
from datetime import datetime, timezone, timedelta
import numpy as np
import pandas as pd
import lightgbm as lgb

from backend.core.logging_config import get_logger
from backend.services.ml.calibration import calibrator
from backend.services.ml.ensemble import compute_uncertainty_metrics, ensemble_predictor
from backend.services.ml.lstm_model import lstm_predictor
from backend.services.ml.transformer_model import transformer_predictor
from backend.services.ml.feature_engineering import (
    FEATURE_NAMES, N_FEATURES, ALPHA_EXTENDED_FEATURE_NAMES, N_EXTENDED_FEATURES, SEQUENCE_LENGTH,
    engineer_features, compute_target_3class, build_sequences, build_latest_sequence,
    normalize_feature_dict,
)


def compute_conformal_abstain(p_sell: float, p_hold: float, p_buy: float, margin_floor: float = 0.08) -> dict[str, object]:
    """U-094: Split-conformal abstention wrapper when class probabilities lack clear separation."""
    probs = sorted([float(p_sell), float(p_hold), float(p_buy)], reverse=True)
    margin = probs[0] - probs[1]
    abstain = margin < margin_floor
    return {
        "abstain": bool(abstain),
        "conviction_margin": round(margin, 4),
        "status": "ABSTAIN_LOW_CONVICTION" if abstain else "CONFIDENT",
    }


def compute_feature_psi(expected: np.ndarray, actual: np.ndarray, bins: int = 10) -> float:
    """U-099: Population Stability Index (PSI) for live feature drift monitoring."""
    exp = np.asarray(expected, dtype=np.float64)
    act = np.asarray(actual, dtype=np.float64)
    exp = exp[np.isfinite(exp)]
    act = act[np.isfinite(act)]
    if len(exp) < 20 or len(act) < 20:
        return 0.0
    quantiles = np.linspace(0.0, 1.0, bins + 1)
    edges = np.unique(np.quantile(exp, quantiles))
    if len(edges) < 3:
        return 0.0
    edges[0] = -np.inf
    edges[-1] = np.inf
    exp_cnt, _ = np.histogram(exp, bins=edges)
    act_cnt, _ = np.histogram(act, bins=edges)
    exp_pct = np.clip(exp_cnt / max(1, len(exp)), 1e-4, 1.0)
    act_pct = np.clip(act_cnt / max(1, len(act)), 1e-4, 1.0)
    psi = float(np.sum((act_pct - exp_pct) * np.log(act_pct / exp_pct)))
    return round(max(0.0, psi), 4)

logger = get_logger(__name__)

_IST = timezone(timedelta(hours=5, minutes=30))
_BENCHMARK_LOCK = threading.Lock()
_BENCHMARK_CANDLES: dict[str, list[dict]] = {"nifty": [], "vix": []}


def set_benchmark_candles(
    nifty_candles: list[dict] | None = None,
    vix_candles: list[dict] | None = None,
) -> None:
    """Thread-safely cache latest ^NSEI and ^INDIAVIX candles so live ML inference preserves macro regime features."""
    with _BENCHMARK_LOCK:
        if isinstance(nifty_candles, list) and len(nifty_candles) >= 20:
            _BENCHMARK_CANDLES["nifty"] = list(nifty_candles[-300:])
        if isinstance(vix_candles, list) and len(vix_candles) >= 10:
            _BENCHMARK_CANDLES["vix"] = list(vix_candles[-300:])


def _get_benchmark_candles() -> tuple[list[dict], list[dict]]:
    with _BENCHMARK_LOCK:
        return list(_BENCHMARK_CANDLES["nifty"]), list(_BENCHMARK_CANDLES["vix"])


def _candles_to_benchmark_df(candles: list[dict] | None) -> pd.DataFrame | None:
    if not candles:
        return None
    try:
        df = pd.DataFrame(candles).rename(
            columns={"open": "Open", "high": "High", "low": "Low", "close": "Close", "volume": "Volume"}
        )
        if "Close" not in df.columns:
            return None
        if "timestamp" in df.columns:
            df["Date"] = pd.to_datetime(df["timestamp"], format="mixed", errors="coerce")
            df = df.dropna(subset=["Date"]).set_index("Date")
        df["Close"] = pd.to_numeric(df["Close"], errors="coerce")
        df = df.dropna(subset=["Close"])
        return df if not df.empty else None
    except Exception:
        return None

MODEL_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "models"))
MODEL_LARGE_PATH = os.path.join(MODEL_DIR, "lgb_model_largecap.txt")
MODEL_MID_PATH = os.path.join(MODEL_DIR, "lgb_model_midcap.txt")
MODEL_SMALL_PATH = os.path.join(MODEL_DIR, "lgb_model_smallcap.txt")
MODEL_MICRO_PATH = os.path.join(MODEL_DIR, "lgb_model_microcap.txt")

# Legacy 17-feature list kept for backward compat when loading old models
LEGACY_FEATURES = [
    'rsi_14', 'rsi_z', 'macd_hist', 'stoch_k', 'cci_20',
    'atr_pct', 'bb_pct_b', 'bb_width_norm',
    'ema9_ratio', 'ema21_ratio', 'ema_cross', 'golden_death',
    'adx_14', 'price_return_5d', 'price_return_20d', 'vol_ratio',
    'rs_momentum_20d'
]

# Complete set of Benchmark Indices and Large Cap Heavyweights
LARGE_CAP_SYMBOLS = {
    "^NSEI", "^NSEBANK", "^CNXIT", "^CNXAUTO", "^CNXENERGY", "^CNXREALTY",
    "^CNXMETAL", "^CNXFMCG", "^CNXPHARMA", "^NSEMDCP50", "^BSESN",
    "RELIANCE.NS", "TCS.NS", "HDFCBANK.NS", "ICICIBANK.NS", "INFY.NS",
    "ITC.NS", "SBIN.NS", "BHARTIARTL.NS", "HINDUNILVR.NS", "LT.NS",
    "AXISBANK.NS", "KOTAKBANK.NS", "MARUTI.NS", "SUNPHARMA.NS", "TITAN.NS",
    "ULTRACEMCO.NS", "ASIANPAINT.NS", "NTPC.NS", "TATAMOTORS.NS", "TMPV.NS", "TMCV.NS", "BAJFINANCE.NS",
    "POWERGRID.NS", "M&M.NS", "ADANIENT.NS", "TATASTEEL.NS", "COALINDIA.NS",
    "JSWSTEEL.NS", "HCLTECH.NS", "BAJAJFINSV.NS", "ONGC.NS", "GRASIM.NS",
    "TECHM.NS", "NESTLEIND.NS", "HDFCLIFE.NS", "BRITANNIA.NS", "ADANIPORTS.NS",
    "SBILIFE.NS", "DRREDDY.NS", "EICHERMOT.NS", "INDUSINDBK.NS", "WIPRO.NS",
    "CIPLA.NS", "DIVISLAB.NS", "BPCL.NS", "TATACONSUM.NS", "APOLLOHOSP.NS",
    "HEROMOTOCO.NS", "BAJAJ-AUTO.NS", "HINDALCO.NS", "LTIM.NS", "LTM.NS", "BEL.NS",
    "TRENT.NS", "VBL.NS", "PIDILITIND.NS", "CHOLAFIN.NS", "SHREECEM.NS",
    "SIEMENS.NS", "ABB.NS", "HAVELLS.NS", "DLF.NS", "GAIL.NS", "INDIGO.NS"
}

MID_CAP_SYMBOLS = {
    "DIXON.NS", "POLYCAB.NS", "PERSISTENT.NS", "CUMMINSIND.NS", "FEDERALBNK.NS",
    "ASTRAL.NS", "VOLTAS.NS", "ASHOKLEY.NS", "INDHOTEL.NS", "BHARATFORG.NS",
    "COFORGE.NS", "SUPREMEIND.NS", "TATACOMM.NS", "GODREJPROP.NS", "OBEROIRLTY.NS",
    "AUROPHARMA.NS", "LUPIN.NS", "BALKRISIND.NS", "COLPAL.NS", "MPHASIS.NS",
    "MAXHEALTH.NS", "ABCAPITAL.NS", "DALBHARAT.NS", "PIIND.NS", "PAGEIND.NS",
    "JUBLFOOD.NS", "TORNTPOWER.NS", "APOLLOTYRE.NS", "IDFCFIRSTB.NS", "SRF.NS",
    "TVSMOTOR.NS", "DABUR.NS", "GODREJCP.NS", "MARICO.NS", "TORNTPHARM.NS",
    "SUNDARMFIN.NS", "FORTIS.NS", "IPCALAB.NS", "BIOCON.NS", "TATAPOWER.NS",
    "NHPC.NS", "RECLTD.NS", "PFC.NS", "NMDC.NS", "SAIL.NS", "PRESTIGE.NS",
    "KPITTECH.NS", "TATAELXSI.NS", "BERGEPAINT.NS", "PETRONET.NS", "BRIGADE.NS",
}


def resolve_cap_segment(symbol: str = "", market_cap: float = 0.0) -> str:
    """Resolve canonical 4-tier market cap bucket: LARGE_CAP, MID_CAP, SMALL_CAP, or MICRO_CAP."""
    norm_sym = (symbol or "").strip().upper()
    if market_cap and market_cap > 0:
        if market_cap >= 200_000_000_000.0:  # >= ₹20,000 Cr
            return "LARGE_CAP"
        if market_cap >= 50_000_000_000.0:   # ₹5,000–₹20,000 Cr
            return "MID_CAP"
        if market_cap >= 5_000_000_000.0:    # ₹500–₹5,000 Cr
            return "SMALL_CAP"
        return "MICRO_CAP"                   # < ₹500 Cr

    if norm_sym in LARGE_CAP_SYMBOLS:
        return "LARGE_CAP"
    if norm_sym in MID_CAP_SYMBOLS:
        return "MID_CAP"
    return "SMALL_CAP"


class AIEngineService:
    def __init__(self):
        self.models: dict = {}
        self.explainers: dict = {}
        self._model_features: dict = {}   # tracks which feature set each model uses
        self._model_mtimes: dict[str, Optional[float]] = {}
        self._load_models()

    @staticmethod
    def _cap_paths():
        return (
            ("large", MODEL_LARGE_PATH),
            ("mid", MODEL_MID_PATH),
            ("small", MODEL_SMALL_PATH),
            ("micro", MODEL_MICRO_PATH),
        )

    def _snapshot_model_mtimes(self) -> dict[str, Optional[float]]:
        mtimes: dict[str, Optional[float]] = {}
        for cap_key, model_path in self._cap_paths():
            try:
                mtimes[cap_key] = os.path.getmtime(model_path) if os.path.exists(model_path) else None
            except OSError:
                mtimes[cap_key] = None
        return mtimes

    def _maybe_hot_reload(self) -> bool:
        """Automatically hot-reload LightGBM/calibrator weights when updated on disk by Celery workers."""
        cur_mtimes = self._snapshot_model_mtimes()
        reloaded = False
        if cur_mtimes != self._model_mtimes:
            self.models = {}
            self.explainers = {}
            self._model_features = {}
            self._load_models()
            reloaded = True
        if hasattr(calibrator, "reload_if_stale") and calibrator.reload_if_stale():
            reloaded = True
        return reloaded

    def _load_models(self):
        """Load 4-cap LightGBM models (large, mid, small, micro); DL models load via singletons."""
        try:
            self._model_mtimes = self._snapshot_model_mtimes()
            for cap_key, model_path in self._cap_paths():
                if os.path.exists(model_path):
                    m = lgb.Booster(model_file=model_path)
                    self.models[cap_key] = m
                    n_feat = m.num_feature()
                    self._model_features[cap_key] = FEATURE_NAMES if n_feat == N_FEATURES else LEGACY_FEATURES
                    try:
                        import shap
                        self.explainers[cap_key] = shap.TreeExplainer(m)
                    except Exception:
                        pass

            logger.info(
                "Loaded %d LightGBM model(s) %s. LSTM ready=%s, Transformer ready=%s.",
                len(self.models), sorted(self.models.keys()), lstm_predictor.is_ready(), transformer_predictor.is_ready()
            )
        except Exception as e:
            logger.error("Failed to load LightGBM models: %s", e)

    def reload_models(self):
        self.models = {}
        self.explainers = {}
        self._model_features = {}
        self._load_models()
        calibrator.load()
        try:
            lstm_predictor.reload()
        except Exception as exc:
            logger.debug("LSTM reload note: %s", exc)
        try:
            transformer_predictor.reload()
        except Exception as exc:
            logger.debug("Transformer reload note: %s", exc)

    # ──────────────────────────────────────────────────────────────────────────
    def score(
        self,
        indicators: dict,
        symbol: str = "",
        market_cap: float = 0,
        compute_shap: bool = True,
        candles: list[dict] | None = None,
        trading_mode: str = "SWING",      # SWING, INTRADAY, FNO
        segment: str = "AUTO",            # AUTO, LARGE_CAP, MID_CAP, SMALL_CAP, FAST_GROWTH
        fundamentals: dict | None = None,
        nifty_candles: list[dict] | None = None,
        vix_candles: list[dict] | None = None,
    ) -> dict:
        """
        Compute AI ensemble score with multi-mode and market-cap specialization.

        Args:
            indicators: dict of latest indicator values (from IndicatorService)
            symbol: stock symbol for routing
            market_cap: market cap in INR for routing
            compute_shap: whether to compute SHAP explanations
            candles: optional list of OHLCV candle dicts for DL sequence inference
            trading_mode: 'SWING' (1-11d), 'INTRADAY' (5m/15m with VWAP), 'FNO' (Derivatives)
            segment: 'LARGE_CAP', 'MID_CAP', 'SMALL_CAP', 'FAST_GROWTH', or 'AUTO'
            fundamentals: optional corporate fundamentals dict (PE, ROE, Debt/Equity, etc.)

        Returns:
            Standardised AI score dict with probabilities, direction, confidence, and specialized strategy.
        """
        # Auto-reload if models or calibrators were updated on disk across containers
        self._maybe_hot_reload()

        mode_upper = trading_mode.upper() if trading_mode else "SWING"
        funds = fundamentals or {}
        
        # 1. Resolve Market Cap & Strategy Segment across all 4 cap tiers
        resolved_cap = resolve_cap_segment(symbol, market_cap)
        resolved_segment = segment.upper() if segment and segment.upper() != "AUTO" else "AUTO"
        if resolved_segment == "AUTO":
            rg = float(funds.get("revenue_growth") or 0.0)
            roe_val = float(funds.get("roe") or 0.0)
            de_val = float(funds.get("debt_to_equity") or 0.0)
            if rg >= 0.15 and roe_val >= 0.14 and de_val < 1.2:
                resolved_segment = "FAST_GROWTH"
            else:
                resolved_segment = resolved_cap

        try:
            # Normalize any unadjusted split/bonus jumps in candle sequences before DL models execute
            corp_meta = None
            eval_candles = candles
            if candles and isinstance(candles, list) and len(candles) >= 2:
                try:
                    from backend.services.corporate_actions_service import corporate_actions_service
                    eval_candles, corp_meta = corporate_actions_service.adjust_candles_for_corporate_actions(
                        candles, symbol=symbol
                    )
                except Exception:
                    eval_candles = candles

            # ── Step 1 & 2: Compute 48-feature vector + run DL sequence & LightGBM ─
            lstm_probs = None
            transformer_probs = None
            latest_feat_vec = None
            vix_norm_val = 0.0
            if eval_candles and len(eval_candles) >= SEQUENCE_LENGTH + 50:
                lstm_probs, transformer_probs, latest_feat_vec = self._dl_predict_with_features(
                    eval_candles,
                    delivery_pct=float(funds["delivery_pct"]) if funds.get("delivery_pct") is not None else None,
                    nifty_candles=nifty_candles,
                    vix_candles=vix_candles,
                )
                if latest_feat_vec is not None and len(latest_feat_vec) >= 48:
                    vix_norm_val = float(latest_feat_vec[43])  # vix_norm index in FEATURE_NAMES

            lgb_probs, explanations = self._lgb_predict(
                indicators,
                symbol,
                market_cap,
                compute_shap,
                segment=resolved_segment,
                feature_vec_override=latest_feat_vec,
            )

            # ── Step 3: Ensemble + Uncertainty ────────────────────────────────────
            model_keys = []
            if lgb_probs is not None:
                model_keys.append("lgb")
            if lstm_probs is not None:
                model_keys.append("lstm")
            if transformer_probs is not None:
                model_keys.append("tfm")

            if not model_keys:
                res = self._neutral_response(symbol, indicators)
            else:
                ensemble_probs = ensemble_predictor.predict(
                    lgb_probs,
                    lstm_probs,
                    transformer_probs,
                    vix_norm=vix_norm_val,
                )
                uncertainty = compute_uncertainty_metrics(lgb_probs, lstm_probs, transformer_probs, ensemble_probs)
                
                # Mode-specific probability calibration
                if mode_upper == "INTRADAY":
                    # Intraday amplifies short-term momentum; higher conviction required
                    vwap_val = float(indicators.get("vwap") or indicators.get("close") or 1.0)
                    close_val = float(indicators.get("close") or 1.0)
                    vwap_bias = 0.05 if close_val > vwap_val else -0.05
                    p_buy = np.clip(ensemble_probs[2] + vwap_bias, 0.01, 0.98)
                    p_sell = np.clip(ensemble_probs[0] - vwap_bias, 0.01, 0.98)
                    p_hold = max(0.01, 1.0 - (p_buy + p_sell))
                    total = p_buy + p_sell + p_hold
                    ensemble_probs = np.array([p_sell / total, p_hold / total, p_buy / total], dtype=np.float32)

                res = ensemble_predictor.format_result(
                    symbol,
                    ensemble_probs,
                    model_keys,
                    explanations,
                    uncertainty=uncertainty,
                )
                if latest_feat_vec is not None:
                    res["latest_feature_vector"] = [round(float(v), 5) for v in latest_feat_vec]

            # ── Step 4: Inject Specialized Mode & Segment Metadata ───────────────
            res["trading_mode"] = mode_upper
            res["segment"] = resolved_segment
            if corp_meta and (corp_meta.get("adjusted") or corp_meta.get("recent_events")):
                res["corporate_action_adjusted"] = bool(corp_meta.get("adjusted"))
                res["corporate_action_factor"] = corp_meta.get("cumulative_factor", 1.0)
            
            if mode_upper == "INTRADAY":
                res["intraday_execution"] = {
                    "timeframe": "5m / 15m",
                    "exit_time": "15:15 IST (Auto Square-Off)",
                    "vwap_status": "ABOVE_VWAP (Long Bias)" if float(indicators.get("close", 1)) >= float(indicators.get("vwap", 0) or 0) else "BELOW_VWAP (Short Bias)"
                }
            elif mode_upper == "FNO":
                direction = res.get("score", "HOLD")
                est_vix = 15.0 + (vix_norm_val * 10.0)
                if est_vix <= 0:
                    est_vix = 15.0
                dyn_ivr = round(float(np.clip(((est_vix - 10.5) / 18.5) * 100.0, 5.0, 99.0)), 1)
                res["fno_strategy"] = {
                    "instrument": "F&O Stock Options / Futures",
                    "recommended_structure": (
                        "Bull Call Spread (Buy ATM Call, Sell OTM Call)" if direction == "BUY"
                        else "Bear Put Spread (Buy ATM Put, Sell OTM Put)" if direction == "SELL"
                        else "Iron Condor / Long Strangle (Rangebound / Volatility)"
                    ),
                    "iv_percentile": dyn_ivr,
                }

            if resolved_segment == "FAST_GROWTH":
                res["growth_specialist"] = {
                    "is_fast_growth": True,
                    "thesis": "High Revenue Growth (>15%) + Robust Capital Efficiency (ROCE >14%) + Low Debt"
                }

            return res

        except Exception as e:
            logger.warning("AI model inference error for %s: %s; using neutral response fallback.", symbol, e)
            res = self._neutral_response(symbol, indicators)
            res["trading_mode"] = mode_upper
            res["segment"] = resolved_segment
            return res

    # ──────────────────────────────────────────────────────────────────────────
    def _lgb_predict(
        self,
        indicators: dict,
        symbol: str,
        market_cap: float,
        compute_shap: bool,
        segment: str = "AUTO",
        feature_vec_override: np.ndarray | None = None,
    ) -> tuple[np.ndarray | None, list[dict]]:
        """Run 4-cap LightGBM inference with segment routing. Returns (probs_3class, shap_explanations)."""
        seg_upper = (segment or "AUTO").upper()
        cap_key_default = {
            "LARGE_CAP": "large",
            "MID_CAP": "mid",
            "SMALL_CAP": "small",
            "MICRO_CAP": "micro",
        }.get(seg_upper)

        if cap_key_default is None:
            resolved = resolve_cap_segment(symbol, market_cap)
            cap_key_default = {"LARGE_CAP": "large", "MID_CAP": "mid", "SMALL_CAP": "small", "MICRO_CAP": "micro"}.get(resolved, "small")

        fallback_order = {
            "large": ("large", "mid", "small", "micro"),
            "mid": ("mid", "small", "large", "micro"),
            "small": ("small", "mid", "micro", "large"),
            "micro": ("micro", "small", "mid", "large"),
        }.get(cap_key_default, ("small", "large"))

        model_key = next((k for k in fallback_order if k in self.models), None)
        model = self.models.get(model_key) if model_key else None
        if model is None:
            return None, []

        feat_list = self._model_features.get(model_key, LEGACY_FEATURES)
        # Guard: model must have at least the minimum required indicator keys
        if not all(k in indicators for k in ['rsi_14', 'macd', 'ema_9']):
            return None, []

        try:
            if feature_vec_override is not None and len(feature_vec_override) == len(feat_list) and len(feat_list) == N_FEATURES:
                fv = [float(x) for x in feature_vec_override]
            else:
                fv = self._build_feature_vector(indicators, feat_list)
            X_arr = np.asarray([fv], dtype=np.float32)

            raw = model.predict(X_arr)
            # Handle both 1D (binary/regression) and 2D (multiclass) output
            if isinstance(raw, np.ndarray) and raw.ndim == 2 and raw.shape[1] == 3:
                # 3-class multiclass output [sell_prob, hold_prob, buy_prob]
                probs = raw[0].astype(np.float32)
            else:
                # Binary legacy model — convert to 3-class pseudo-probabilities
                p_up = float(calibrator.calibrate(float(raw[0])))
                p_up = np.clip(p_up, 0.0, 1.0)
                p_down = 1.0 - p_up
                # Allocate hold probability by removing from both extremes
                hold = max(0.0, 1.0 - abs(p_up - p_down))
                p_up_adj = p_up * (1.0 - hold / 2.0)
                p_down_adj = p_down * (1.0 - hold / 2.0)
                total = p_down_adj + hold + p_up_adj
                probs = np.array(
                    [p_down_adj / total, hold / total, p_up_adj / total],
                    dtype=np.float32,
                )

            # SHAP explanations
            explanations = []
            if compute_shap and model_key in self.explainers:
                try:
                    explainer = self.explainers[model_key]
                    shap_vals = explainer.shap_values(X_arr)
                    if isinstance(shap_vals, list):
                        sv = shap_vals[-1][0]  # last class (buy) in multiclass
                    else:
                        sv = shap_vals[0]
                    for i, fname in enumerate(feat_list):
                        contrib = float(sv[i])
                        if abs(contrib) > 0.01:
                            explanations.append({
                                "feature": fname.upper(),
                                "value": round(float(X_arr[0, i]), 4),
                                "contribution": round(abs(contrib), 4),
                                "direction": "bullish" if contrib > 0 else "bearish",
                                "reason": f"{model_key.capitalize()}Cap: {fname} is {'bullish' if contrib > 0 else 'bearish'}",
                            })
                    explanations = sorted(explanations, key=lambda x: x["contribution"], reverse=True)[:5]
                except Exception as ex:
                    logger.debug("SHAP bypassed: %s", ex)

            return probs, explanations
        except Exception as e:
            logger.error("LightGBM prediction failed for %s: %s", symbol, e)
            return None, []

    def _build_feature_vector(self, indicators: dict, feat_list: list[str]) -> list[float]:
        """Convert indicators dict to a flat feature vector matching feat_list order."""
        def _f(val, default=0.0):
            try:
                return float(val) if val is not None else default
            except (ValueError, TypeError):
                return default

        price = _f(indicators.get("close", 1.0), 1.0) or 1.0
        macd_dict = indicators.get("macd") or {}
        bb = indicators.get("bb") or {}
        bb_upper = _f(bb.get("upper", price * 1.05), price * 1.05)
        bb_lower = _f(bb.get("lower", price * 0.95), price * 0.95)
        bb_mid = _f(bb.get("middle", price), price)

        ema9 = _f(indicators.get("ema_9", price), price) or price
        ema21 = _f(indicators.get("ema_21", price), price) or price
        ema50 = _f(indicators.get("ema_50", price), price) or price
        sma200 = _f(indicators.get("sma_200", price), price) or price

        rsi_14 = _f(indicators.get("rsi_14", 50.0), 50.0)
        vol = _f(indicators.get("volume", 0.0))
        vol_sma20 = _f(indicators.get("vol_sma_20", 1.0), 1.0) or 1.0

        atr = _f(indicators.get("atr_14", price * 0.02), price * 0.02)

        # Live macro & benchmark regime fallback from cached benchmark frames when omitted in indicators
        cached_nifty, cached_vix = _get_benchmark_candles()
        inferred_nifty_regime = _f(indicators.get("nifty_trend_regime", 0.0))
        if inferred_nifty_regime == 0.0 and len(cached_nifty) >= 50:
            try:
                nc = pd.Series([float(c.get("close", 0.0)) for c in cached_nifty if c.get("close")], dtype=np.float64)
                if len(nc) >= 50:
                    ne20 = float(nc.ewm(span=20, adjust=False).mean().iloc[-1])
                    ne50 = float(nc.ewm(span=50, adjust=False).mean().iloc[-1])
                    inferred_nifty_regime = float(np.clip((ne20 - ne50) / max(ne50, 1e-8), -0.3, 0.3))
            except Exception:
                pass
        inferred_vix_norm = _f(indicators.get("vix_norm", 0.0))
        inferred_vix_chg5 = _f(indicators.get("vix_change_5d", 0.0))
        if inferred_vix_norm == 0.0 and len(cached_vix) >= 6:
            try:
                vc = [float(c.get("close", 0.0)) for c in cached_vix if c.get("close")]
                if len(vc) >= 6 and vc[-6] > 0:
                    inferred_vix_norm = float(np.clip((vc[-1] - 15.0) / 10.0, -1.5, 4.0))
                    inferred_vix_chg5 = float(np.clip((vc[-1] / vc[-6]) - 1.0, -1.0, 2.0))
            except Exception:
                pass

        # Real cyclical calendar encoding from bar timestamp or current IST session
        ts_raw = indicators.get("timestamp")
        dt_ref = None
        if ts_raw:
            try:
                dt_ref = pd.to_datetime(ts_raw, errors="coerce")
                if pd.isna(dt_ref):
                    dt_ref = None
            except Exception:
                dt_ref = None
        if dt_ref is None:
            dt_ref = datetime.now(_IST)
        dow = float(dt_ref.weekday())
        mon = float(dt_ref.month)
        wd_sin = math.sin(2.0 * math.pi * dow / 5.0)
        wd_cos = math.cos(2.0 * math.pi * dow / 5.0)
        mo_sin = math.sin(2.0 * math.pi * (mon - 1.0) / 12.0)
        mo_cos = math.cos(2.0 * math.pi * (mon - 1.0) / 12.0)

        # Build lookup for all possible features
        feat_map = {
            "rsi_14": rsi_14,
            "rsi_z": (rsi_14 - 50.0) / 15.0,
            "macd_hist": float(np.clip(_f(macd_dict.get("histogram", 0.0)) / max(atr, 1e-6), -5.0, 5.0)) if macd_dict.get("histogram") is not None else 0.0,
            "stoch_k": _f(indicators.get("stoch_k", 50.0), 50.0),
            "cci_20": _f(indicators.get("cci_20", 0.0)),
            "atr_pct": atr / price,
            "bb_pct_b": (price - bb_lower) / (bb_upper - bb_lower + 1e-8),
            "bb_width_norm": (bb_upper - bb_lower) / (bb_mid + 1e-8),
            "williams_r": _f(indicators.get("williams_r", -50.0), -50.0),
            "mfi_14": _f(indicators.get("mfi_14", 50.0), 50.0),
            "ema9_ratio": price / ema9 - 1.0,
            "ema21_ratio": price / ema21 - 1.0,
            "ema_cross": ema9 / ema21 - 1.0,
            "golden_death_cont": (ema50 - sma200) / (sma200 + 1e-8),
            # Legacy binary golden_death for old models
            "golden_death": 1.0 if ema50 > sma200 else -1.0,
            "adx_14": _f(indicators.get("adx_14", 20.0), 20.0),
            "obv_ratio": _f(indicators.get("obv_ratio", 1.0), 1.0),
            "price_return_5d": _f(indicators.get("price_return_5d", 0.0)),
            "price_return_20d": _f(indicators.get("price_return_20d", 0.0)),
            "price_acceleration": _f(indicators.get("price_return_5d", 0.0)) - _f(indicators.get("price_return_20d", 0.0)) / 4.0,
            "vol_ratio": float(np.clip(vol / vol_sma20, 0.0, 10.0)),
            "rs_momentum_20d": _f(indicators.get("rs_momentum_20d", _f(indicators.get("price_return_5d", 0.0)) - _f(indicators.get("price_return_20d", 0.0)) / 4.0)),
            "dist_52w_high": _f(indicators.get("dist_52w_high", 0.0)),
            "dist_52w_low": _f(indicators.get("dist_52w_low", 0.0)),
            "gap_flag": _f(indicators.get("gap_flag", 0.0)),
            "vol_spike": 1.0 if vol > vol_sma20 * 2.5 else 0.0,
            "doji_flag": _f(indicators.get("doji_flag", 0.0)),
            "week_day_sin": wd_sin,
            "week_day_cos": wd_cos,
            "month_sin": mo_sin,
            "month_cos": mo_cos,
            "atr_norm_return_5d": float(np.clip(_f(indicators.get("price_return_5d", 0.0)) / max(atr / price, 0.005), -8.0, 8.0)),
            "atr_norm_return_20d": float(np.clip(_f(indicators.get("price_return_20d", 0.0)) / max(atr / price, 0.005), -8.0, 8.0)),
            "log_turnover": float(np.log10(max(price * vol, 1.0)) / 10.0),
            "candle_range_atr": 1.0,
            "macro_shock_proxy": _f(indicators.get("macro_shock_proxy", 0.0)),
            "catalyst_trend_score": float(((price > ema9) + (ema9 > ema21) + (ema21 > ema50) + (ema50 > sma200)) / 2.0 - 1.0),
            "garman_klass_vol_14": float(np.clip(atr / price, 0.005, 0.20)),
            "amihud_illiquidity": float(np.log1p(0.01 / max((price * vol) / 1e7, 0.05))),
            "choppiness_14": _f(indicators.get("choppiness_14", 0.0)),
            "mad_vol_ratio": _f(indicators.get("mad_vol_ratio", 0.0)),
            "beta_60d": _f(indicators.get("beta_60d", 1.0), 1.0),
            "idiosyncratic_alpha_20d": _f(indicators.get("idiosyncratic_alpha_20d", _f(indicators.get("price_return_20d", 0.0)))),
            "nifty_trend_regime": inferred_nifty_regime,
            "vix_norm": inferred_vix_norm,
            "vix_change_5d": inferred_vix_chg5,
            "downside_dev_20d": float(np.clip((atr / price) * 0.7, 0.005, 0.20)),
            "obv_price_divergence": _f(indicators.get("obv_price_divergence", 0.0)),
            "delivery_conviction_z": _f(indicators.get("delivery_conviction_z", 0.0)),
        }
        if len(feat_list) in (N_FEATURES, N_EXTENDED_FEATURES):
            return normalize_feature_dict(feat_map, feat_list)
        return [feat_map.get(f, 0.0) for f in feat_list]

    def _dl_predict_with_features(
        self,
        candles: list[dict],
        delivery_pct: float | None = None,
        nifty_candles: list[dict] | None = None,
        vix_candles: list[dict] | None = None,
    ) -> tuple[np.ndarray | None, np.ndarray | None, np.ndarray | None]:
        """Build 48-feature sequence from candles and run LSTM + Transformer + latest tabular vector."""
        lstm_probs = None
        transformer_probs = None
        latest_vec = None

        try:
            df = pd.DataFrame(candles)
            df = df.rename(columns={
                "open": "Open", "high": "High", "low": "Low",
                "close": "Close", "volume": "Volume"
            })
            if "timestamp" in df.columns:
                df["Date"] = pd.to_datetime(df["timestamp"], format="mixed", errors="coerce")
                df = df.dropna(subset=["Date"])
                df = df.set_index("Date")

            cached_nifty, cached_vix = _get_benchmark_candles()
            nifty_df = _candles_to_benchmark_df(nifty_candles or cached_nifty)
            vix_df = _candles_to_benchmark_df(vix_candles or cached_vix)

            df_feat = engineer_features(df, nifty_df=nifty_df, vix_df=vix_df, delivery_pct=delivery_pct)
            last_seq = build_latest_sequence(df_feat)
            if last_seq is None:
                return None, None, None

            latest_vec = last_seq[-1].copy()

            if lstm_predictor.is_ready():
                lstm_probs = lstm_predictor.predict_proba(last_seq)

            if transformer_predictor.is_ready():
                transformer_probs = transformer_predictor.predict_proba(last_seq)

        except Exception as e:
            logger.debug("DL sequence prediction failed: %s", e)

        return lstm_probs, transformer_probs, latest_vec

    def _dl_predict(self, candles: list[dict]) -> tuple[np.ndarray | None, np.ndarray | None]:
        """Backward-compatible wrapper returning (lstm_probs, transformer_probs)."""
        l_p, t_p, _ = self._dl_predict_with_features(candles)
        return l_p, t_p

    def _neutral_response(self, symbol: str, indicators: dict = None) -> dict:
        """Z-score math formula emergency fallback when no models are loaded."""
        if indicators is None:
            indicators = {}

        rsi = float(indicators.get('rsi_14', 50))
        z_rsi = (rsi - 50) / 15.0

        price = float(indicators.get("close", 1))
        ema9 = float(indicators.get('ema_9', price))
        ema21 = float(indicators.get('ema_21', price))
        z_ema = 1.5 if ema9 > ema21 else -1.5

        # Incorporate ADX for trend strength
        adx = float(indicators.get('adx_14', 20))
        adx_mult = min(adx / 25.0, 1.5)

        total_z = ((z_rsi + z_ema) / 2.0) * adx_mult

        import math
        p_buy = 1.0 / (1.0 + math.exp(-total_z))
        p_sell = 1.0 - p_buy
        p_hold = max(0.0, 1.0 - abs(p_buy - p_sell))
        # Renormalise
        total = p_sell * (1 - p_hold / 2) + p_hold + p_buy * (1 - p_hold / 2)
        sell_f = p_sell * (1 - p_hold / 2) / total
        hold_f = p_hold / total
        buy_f = p_buy * (1 - p_hold / 2) / total

        if buy_f > 0.50:
            direction = "BUY"
        elif sell_f > 0.50:
            direction = "SELL"
        else:
            direction = "HOLD"

        confidence = max(sell_f, hold_f, buy_f)

        return {
            "symbol": symbol,
            "score": direction,
            "probabilities": {
                "sell": round(sell_f, 4),
                "hold": round(hold_f, 4),
                "buy": round(buy_f, 4),
            },
            "confidence": round(confidence, 4),
            "model": "math_zscore_fallback",
            "explanation": [
                {"feature": "RSI_Z", "value": round(z_rsi, 2), "contribution": abs(z_rsi),
                 "direction": "bullish" if z_rsi > 0 else "bearish", "reason": "RSI momentum"},
                {"feature": "EMA_Z", "value": round(z_ema, 2), "contribution": abs(z_ema),
                 "direction": "bullish" if z_ema > 0 else "bearish", "reason": "Short-term trend"},
                {"feature": "ADX", "value": round(adx, 1), "contribution": adx_mult,
                 "direction": "bullish" if adx > 25 else "neutral", "reason": "Trend strength"},
            ],
        }


ai_engine_service = AIEngineService()
