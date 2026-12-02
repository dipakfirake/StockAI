"""
Versioned Model Vault, Backup Checksums & Instant Rollback Registry (Module 0).

Covers all 4 top-level trading categories and behavioral sub-categories:
  1. EQUITY   (Full NSE+BSE): Large / Mid / Small / Micro Cap + BiLSTM / Transformer / Calibrators
  2. INTRADAY (~200 Liquid):  Trend Burst vs Steady VWAP Mean-Reversion
  3. FUTURES  (~190 F&O):     Index Futures vs Stock Futures OI/Basis
  4. OPTIONS  (~190 F&O):     Call (CE), Put (PE) & Volatility Regime

All backups live inside `backend/models/vault/` (tracked by Git, NOT ignored by `backups/`),
every file is SHA-256 verified before rollback, and live hot-reload refreshes singletons cleanly.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from backend.core.audit_logger import log_security_event
from backend.core.logging_config import get_logger

logger = get_logger(__name__)

_DEFAULT_MODEL_DIR = Path(__file__).resolve().parents[2] / "models"
_DEFAULT_VAULT_DIR = _DEFAULT_MODEL_DIR / "vault"
_VALID_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,63}$")


@dataclass(frozen=True)
class ModelSlotSpec:
    slot_id: str
    category: str       # EQUITY | INTRADAY | FUTURES | OPTIONS
    sub_category: str   # LARGE_CAP | MID_CAP | SMALL_CAP | MICRO_CAP | TREND_BURST | ...
    filename: str
    behavior_profile: str
    universe_scope: str
    fallback_filename: Optional[str] = None
    required_for_baseline: bool = False


MODEL_CATALOG: List[ModelSlotSpec] = [
    # 1. EQUITY (Steady multi-day swing/delivery across ~5,900 NSE+BSE equities)
    ModelSlotSpec(
        slot_id="EQUITY_LARGE_CAP",
        category="EQUITY",
        sub_category="LARGE_CAP",
        filename="lgb_model_largecap.txt",
        behavior_profile="Steady institutional accumulation & relative-strength trends",
        universe_scope="Nifty 50 / Next 50 Large Caps (>= ₹20,000 Cr M-Cap)",
        required_for_baseline=True,
    ),
    ModelSlotSpec(
        slot_id="EQUITY_MID_CAP",
        category="EQUITY",
        sub_category="MID_CAP",
        filename="lgb_model_midcap.txt",
        fallback_filename="lgb_model_smallcap.txt",
        behavior_profile="Balanced earnings-momentum swings with medium beta",
        universe_scope="Mid Cap Equities (₹5,000–₹20,000 Cr M-Cap)",
    ),
    ModelSlotSpec(
        slot_id="EQUITY_SMALL_CAP",
        category="EQUITY",
        sub_category="SMALL_CAP",
        filename="lgb_model_smallcap.txt",
        behavior_profile="High-beta swing expansion with delivery confirmation",
        universe_scope="Small Cap Equities (₹500–₹5,000 Cr M-Cap)",
        required_for_baseline=True,
    ),
    ModelSlotSpec(
        slot_id="EQUITY_MICRO_CAP",
        category="EQUITY",
        sub_category="MICRO_CAP",
        filename="lgb_model_microcap.txt",
        fallback_filename="lgb_model_smallcap.txt",
        behavior_profile="Strict-liquidity asymmetric setups excluding ASM/T2T traps",
        universe_scope="Micro Cap Equities (₹100–₹500 Cr, >= ₹1 Cr Turnover)",
    ),
    ModelSlotSpec(
        slot_id="EQUITY_BILSTM_SEQ",
        category="EQUITY",
        sub_category="SEQUENCE_DL",
        filename="lstm_model.pt",
        behavior_profile="60-bar sequential BiLSTM + Multi-Head Attention crash-aware predictor",
        universe_scope="All Stage-6+ NSE/BSE Funnel Finalists",
        required_for_baseline=True,
    ),
    ModelSlotSpec(
        slot_id="EQUITY_TRANSFORMER_SEQ",
        category="EQUITY",
        sub_category="SEQUENCE_DL",
        filename="transformer_model.pt",
        behavior_profile="Non-local temporal encoder over 60-day multi-regime patterns",
        universe_scope="All Stage-6+ NSE/BSE Funnel Finalists",
        required_for_baseline=True,
    ),
    ModelSlotSpec(
        slot_id="EQUITY_PREBUY_FILL",
        category="EQUITY",
        sub_category="ENTRY_TIMING",
        filename="hgb_prebuy_fill.pkl",
        behavior_profile="Predicts Pre-Buy trigger fill probability & entry feasibility",
        universe_scope="All Qualified Equity Candidates",
        required_for_baseline=True,
    ),
    ModelSlotSpec(
        slot_id="EQUITY_T2_CONDITIONAL",
        category="EQUITY",
        sub_category="TARGET_EXPECTANCY",
        filename="hgb_t2_given_entry.pkl",
        behavior_profile="Predicts conditional Target-2 hit probability net of charges",
        universe_scope="All Qualified Equity Candidates",
        required_for_baseline=True,
    ),
    ModelSlotSpec(
        slot_id="EQUITY_CALIBRATOR",
        category="EQUITY",
        sub_category="META_STACKER",
        filename="meta_calibrator.pkl",
        behavior_profile="OOS isotonic/Platt probability calibration & meta-stacking",
        universe_scope="All Qualified Equity Candidates",
        required_for_baseline=True,
    ),
    # 2. INTRADAY (~200 Liquid NSE/F&O Equities: Vigorous Breakouts vs Steady VWAP)
    ModelSlotSpec(
        slot_id="INTRADAY_TREND_BURST",
        category="INTRADAY",
        sub_category="TREND_BURST",
        filename="lgb_intraday_trend.txt",
        behavior_profile="Vigorous ORB / high-RVOL expansion bursts (09:30–14:15 IST)",
        universe_scope="Top ~200 High-Liquidity NSE & F&O Stocks",
    ),
    ModelSlotSpec(
        slot_id="INTRADAY_STEADY_REVERSION",
        category="INTRADAY",
        sub_category="STEADY_REVERSION",
        filename="lgb_intraday_reversion.txt",
        behavior_profile="Steady VWAP / 21-EMA intraday pullback continuation",
        universe_scope="Top ~200 High-Liquidity NSE & F&O Stocks",
    ),
    # 3. FUTURES (~190 F&O Stocks & Index Futures: Vigorous Basis & OI Squeezes)
    ModelSlotSpec(
        slot_id="FUTURES_INDEX",
        category="FUTURES",
        sub_category="INDEX_FUTURES",
        filename="lgb_futures_index.txt",
        behavior_profile="Vigorous Index Futures basis, Cost-of-Carry & expiry rollover shifts",
        universe_scope="NIFTY, BANKNIFTY, FINNIFTY, MIDCPNIFTY Futures",
    ),
    ModelSlotSpec(
        slot_id="FUTURES_STOCK_OI",
        category="FUTURES",
        sub_category="STOCK_FUTURES",
        filename="lgb_futures_stock.txt",
        behavior_profile="4-Quadrant OI Buildup, Short-Covering Squeeze & MWPL ban guard",
        universe_scope="~190 NSE F&O Eligible Stock Futures",
    ),
    # 4. OPTIONS (~190 F&O Chains: Vigorous Non-Linear Greeks, IV Rank & CE/PE)
    ModelSlotSpec(
        slot_id="OPTIONS_CALL_CE",
        category="OPTIONS",
        sub_category="CALL_CE",
        filename="lgb_options_ce.txt",
        behavior_profile="CE directional Probability-of-Profit net of Theta decay & OI Call wall",
        universe_scope="~190 NSE Option Chains (Calls)",
    ),
    ModelSlotSpec(
        slot_id="OPTIONS_PUT_PE",
        category="OPTIONS",
        sub_category="PUT_PE",
        filename="lgb_options_pe.txt",
        behavior_profile="PE breakdown & portfolio-crash hedge efficiency net of Skew & Theta",
        universe_scope="~190 NSE Option Chains (Puts)",
    ),
    ModelSlotSpec(
        slot_id="OPTIONS_VOL_REGIME",
        category="OPTIONS",
        sub_category="VOLATILITY_REGIME",
        filename="lgb_options_vol.txt",
        behavior_profile="IVR/IVP expansion vs Theta-Crush selector (Debit vs Credit Spread)",
        universe_scope="~190 NSE Option Chains (Volatility)",
    ),
]

# Extra config/report files preserved alongside active model weights
SHARED_ARTIFACT_FILES: List[str] = [
    "lgb_model.txt",
    "queue_b_params.json",
    "ml_report.json",
    "dl_training_report.json",
    "ensemble_oos_report.json",
    "multi_cap_report.json",
    "intraday_report.json",
    "futures_report.json",
    "options_report.json",
]

ALL_TRACKED_ARTIFACTS: List[str] = list(
    dict.fromkeys([spec.filename for spec in MODEL_CATALOG] + SHARED_ARTIFACT_FILES)
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


class ModelRegistry:
    """Thread-safe manager for category model status, immutable backups, and instant rollbacks."""

    def __init__(self, model_dir: Path | str | None = None, vault_dir: Path | str | None = None):
        self.model_dir = Path(model_dir) if model_dir else _DEFAULT_MODEL_DIR
        self.vault_dir = Path(vault_dir) if vault_dir else (self.model_dir / "vault")
        self._lock = threading.RLock()

    @staticmethod
    def validate_tag(tag: str) -> str:
        clean = (tag or "").strip()
        if not _VALID_TAG_RE.match(clean):
            raise ValueError(
                "Invalid backup tag format. Must be 2-64 chars of [A-Za-z0-9._-] starting with alphanumeric."
            )
        if ".." in clean:
            raise ValueError("Invalid path traversal sequence in backup tag.")
        return clean

    def _safe_snapshot_dir(self, tag: str) -> Path:
        clean = self.validate_tag(tag)
        vault_root = self.vault_dir.resolve()
        snap_dir = (self.vault_dir / clean).resolve()
        if vault_root not in snap_dir.parents:
            raise ValueError("Resolved snapshot path escaped vault directory.")
        return snap_dir

    def create_backup(
        self,
        tag: str,
        description: str = "",
        overwrite: bool = False,
        actor: str = "system",
    ) -> Dict[str, Any]:
        """Copy all currently present model/config/report artifacts into vault/<tag>/ with SHA-256 manifest."""
        with self._lock:
            snap_dir = self._safe_snapshot_dir(tag)
            clean_tag = snap_dir.name
            if snap_dir.exists():
                if not overwrite:
                    raise FileExistsError(f"Backup snapshot '{clean_tag}' already exists.")
                shutil.rmtree(snap_dir)

            snap_dir.mkdir(parents=True, exist_ok=True)
            files_meta: Dict[str, Dict[str, Any]] = {}
            total_bytes = 0

            for fname in ALL_TRACKED_ARTIFACTS:
                src = self.model_dir / fname
                if src.is_file():
                    dst = snap_dir / fname
                    shutil.copy2(src, dst)
                    size_b = dst.stat().st_size
                    total_bytes += size_b
                    files_meta[fname] = {
                        "sha256": _sha256_file(dst),
                        "bytes": size_b,
                    }

            if not files_meta:
                raise RuntimeError("No model artifacts found on disk to snapshot.")

            manifest = {
                "tag": clean_tag,
                "description": (description or "").strip()[:300],
                "created_at": datetime.now(timezone.utc).isoformat(),
                "created_by": actor,
                "file_count": len(files_meta),
                "total_bytes": total_bytes,
                "files": files_meta,
            }
            manifest_path = snap_dir / "manifest.json"
            with open(manifest_path, "w", encoding="utf-8") as f:
                json.dump(manifest, f, indent=2, sort_keys=True)

            log_security_event(
                event_type="MODEL_BACKUP_CREATED",
                severity="INFO",
                user_id=actor,
                details={"tag": clean_tag, "file_count": len(files_meta), "total_bytes": total_bytes},
            )
            logger.info("Created verified model backup '%s' (%d files, %.2f MB)", clean_tag, len(files_meta), total_bytes / (1024 * 1024))
            return manifest

    def verify_backup(self, tag: str) -> Dict[str, Any]:
        """Verify every backed-up artifact matches its recorded SHA-256 digest."""
        with self._lock:
            snap_dir = self._safe_snapshot_dir(tag)
            manifest_path = snap_dir / "manifest.json"
            if not snap_dir.is_dir() or not manifest_path.is_file():
                raise FileNotFoundError(f"Backup snapshot '{snap_dir.name}' not found.")

            with open(manifest_path, "r", encoding="utf-8") as f:
                manifest = json.load(f)

            recorded = manifest.get("files") or {}
            mismatches: List[str] = []
            missing: List[str] = []

            for fname, meta in recorded.items():
                fpath = snap_dir / fname
                if not fpath.is_file():
                    missing.append(fname)
                    continue
                actual_hash = _sha256_file(fpath)
                if actual_hash != meta.get("sha256"):
                    mismatches.append(fname)

            ok = (len(mismatches) == 0 and len(missing) == 0 and len(recorded) > 0)
            return {
                "tag": snap_dir.name,
                "integrity_ok": ok,
                "file_count": len(recorded),
                "missing": missing,
                "mismatches": mismatches,
                "created_at": manifest.get("created_at"),
                "description": manifest.get("description", ""),
            }

    def list_backups(self, verify_hashes: bool = False) -> List[Dict[str, Any]]:
        """List all snapshot backups ordered newest first."""
        with self._lock:
            if not self.vault_dir.exists():
                return []
            items: List[Dict[str, Any]] = []
            for entry in self.vault_dir.iterdir():
                if not entry.is_dir():
                    continue
                mpath = entry / "manifest.json"
                if not mpath.is_file():
                    continue
                try:
                    with open(mpath, "r", encoding="utf-8") as f:
                        manifest = json.load(f)
                    row = {
                        "tag": manifest.get("tag", entry.name),
                        "description": manifest.get("description", ""),
                        "created_at": manifest.get("created_at", ""),
                        "created_by": manifest.get("created_by", "system"),
                        "file_count": manifest.get("file_count", 0),
                        "total_mb": round(float(manifest.get("total_bytes", 0)) / (1024 * 1024), 2),
                    }
                    if verify_hashes:
                        ver = self.verify_backup(entry.name)
                        row["integrity_ok"] = ver["integrity_ok"]
                        row["mismatches"] = ver["mismatches"]
                    items.append(row)
                except Exception as exc:
                    logger.warning("Failed reading vault manifest in %s: %s", entry.name, exc)
            items.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
            return items

    def rollback_to_backup(
        self,
        tag: str,
        hot_reload: bool = True,
        save_pre_rollback_snapshot: bool = True,
        actor: str = "system",
    ) -> Dict[str, Any]:
        """
        Verify backup checksum integrity, archive current state safely, atomically restore
        every backed-up model artifact into live MODEL_DIR, and hot-reload singletons.
        """
        with self._lock:
            verification = self.verify_backup(tag)
            if not verification["integrity_ok"]:
                raise ValueError(
                    f"Backup '{tag}' failed SHA-256 verification: missing={verification['missing']}, mismatches={verification['mismatches']}"
                )

            snap_dir = self._safe_snapshot_dir(tag)
            clean_tag = snap_dir.name
            with open(snap_dir / "manifest.json", "r", encoding="utf-8") as f:
                manifest = json.load(f)

            pre_tag = None
            if save_pre_rollback_snapshot:
                ts_suffix = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
                pre_tag = f"pre_rollback_{ts_suffix}"
                try:
                    self.create_backup(
                        pre_tag,
                        description=f"Auto safety snapshot before restoring '{clean_tag}'",
                        overwrite=True,
                        actor=actor,
                    )
                except Exception as exc:
                    logger.debug("Skipped pre-rollback snapshot: %s", exc)
                    pre_tag = None

            self.model_dir.mkdir(parents=True, exist_ok=True)
            restored: List[str] = []
            for fname in (manifest.get("files") or {}).keys():
                src = snap_dir / fname
                dst = self.model_dir / fname
                tmp_dst = self.model_dir / f".tmp_restore_{fname}"
                shutil.copy2(src, tmp_dst)
                os.replace(tmp_dst, dst)
                restored.append(fname)

            reloaded = False
            if hot_reload:
                reloaded = self.hot_reload_all_models()

            log_security_event(
                event_type="MODEL_ROLLBACK_EXECUTED",
                severity="WARNING",
                user_id=actor,
                details={"restored_tag": clean_tag, "pre_rollback_tag": pre_tag, "restored_count": len(restored), "hot_reloaded": reloaded},
            )
            return {
                "restored_tag": clean_tag,
                "pre_rollback_tag": pre_tag,
                "restored_files": restored,
                "hot_reloaded": reloaded,
                "integrity_verified": True,
            }

    @staticmethod
    def hot_reload_all_models() -> bool:
        """Reload LightGBM, calibrators, BiLSTM, and Transformer singletons cleanly in-process."""
        ok = True
        try:
            from backend.services.ai_engine import ai_engine_service
            ai_engine_service.reload_models()
        except Exception as exc:
            logger.warning("Failed reloading ai_engine_service: %s", exc)
            ok = False

        for mod_path, attr in (
            ("backend.services.ml.lstm_model", "lstm_predictor"),
            ("backend.services.ml.transformer_model", "transformer_predictor"),
            ("backend.services.ml.intraday_engine", "intraday_engine"),
            ("backend.services.futures_engine", "futures_engine"),
            ("backend.services.options_intelligence", "options_intelligence"),
        ):
            try:
                module = __import__(mod_path, fromlist=[attr])
                predictor = getattr(module, attr, None)
                if predictor is not None and hasattr(predictor, "reload"):
                    predictor.reload()
            except Exception as exc:
                logger.warning("Failed reloading %s.%s: %s", mod_path, attr, exc)
                ok = False
        return ok

    def get_registry_status(self) -> Dict[str, Any]:
        """Summarize active model slots by Category & Sub-Category without leaking host paths."""
        with self._lock:
            categories: Dict[str, List[Dict[str, Any]]] = {
                "EQUITY": [],
                "INTRADAY": [],
                "FUTURES": [],
                "OPTIONS": [],
            }
            for spec in MODEL_CATALOG:
                primary = self.model_dir / spec.filename
                fallback = (self.model_dir / spec.fallback_filename) if spec.fallback_filename else None

                if primary.is_file():
                    state = "ACTIVE_SPECIALIZED"
                    active_file = spec.filename
                    size_kb = round(primary.stat().st_size / 1024, 1)
                    sha8 = _sha256_file(primary)[:12]
                elif fallback is not None and fallback.is_file():
                    state = "FALLBACK_ALIAS"
                    active_file = spec.fallback_filename
                    size_kb = round(fallback.stat().st_size / 1024, 1)
                    sha8 = _sha256_file(fallback)[:12]
                else:
                    state = "PENDING_MODULE_TRAIN"
                    active_file = None
                    size_kb = 0.0
                    sha8 = None

                categories[spec.category].append({
                    "slot_id": spec.slot_id,
                    "sub_category": spec.sub_category,
                    "expected_artifact": spec.filename,
                    "active_artifact": active_file,
                    "state": state,
                    "size_kb": size_kb,
                    "sha256_prefix": sha8,
                    "behavior_profile": spec.behavior_profile,
                    "universe_scope": spec.universe_scope,
                })

            return {
                "categories": categories,
                "backups": self.list_backups(verify_hashes=False),
            }


model_registry = ModelRegistry()
