"""
Admin API for Multi-Asset Model Registry, Backup Vault & Instant Rollback (Module 0).

All state-mutating operations (backup creation, rollback execution) enforce:
  - Admin RBAC + RFC 6238 Step-Up TOTP MFA (`require_admin_stepup`) when MFA is enabled
  - Strict tag validation against path traversal
  - Pre-rollback SHA-256 checksum verification + automatic pre-rollback snapshot
  - Structured security audit logging without host filesystem path disclosure
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from backend.api.admin import require_admin, require_admin_stepup
from backend.models.user import User
from backend.services.ml.model_registry import model_registry

router = APIRouter(prefix="/admin/models", tags=["Admin Model Registry"])


class ModelBackupRequest(BaseModel):
    tag: str = Field(..., min_length=2, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{1,63}$")
    description: str = Field(default="", max_length=300)
    overwrite: bool = False


class ModelRollbackRequest(BaseModel):
    tag: str = Field(..., min_length=2, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{1,63}$")
    hot_reload: bool = True


@router.get("/status")
async def get_model_registry_status(admin: User = Depends(require_admin)):
    """Inspect active models across Equity (4 caps), Intraday, Futures, Options & Vault backups."""
    return {
        "status": "success",
        **model_registry.get_registry_status(),
    }


@router.get("/verify/{tag}")
async def verify_backup_integrity(tag: str, admin: User = Depends(require_admin)):
    """Verify SHA-256 digests of every backed-up artifact inside a vault snapshot."""
    try:
        res = model_registry.verify_backup(tag)
        return {"status": "success", **res}
    except ValueError as ve:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(ve))
    except FileNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Backup snapshot not found.")


@router.post("/backup")
async def create_model_backup(
    payload: ModelBackupRequest,
    admin: User = Depends(require_admin_stepup),
):
    """Create a checksummed snapshot backup of all current active models."""
    try:
        manifest = model_registry.create_backup(
            tag=payload.tag,
            description=payload.description,
            overwrite=payload.overwrite,
            actor=str(admin.email),
        )
        return {"status": "success", "backup": manifest}
    except ValueError as ve:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(ve))
    except FileExistsError as fe:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(fe))


@router.post("/rollback")
async def rollback_models_to_backup(
    payload: ModelRollbackRequest,
    admin: User = Depends(require_admin_stepup),
):
    """Atomically roll back active models to a SHA-256 verified vault backup with hot-reload."""
    try:
        res = model_registry.rollback_to_backup(
            tag=payload.tag,
            hot_reload=payload.hot_reload,
            save_pre_rollback_snapshot=True,
            actor=str(admin.email),
        )
        return {"status": "success", **res}
    except FileNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Backup snapshot not found.")
    except ValueError as ve:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(ve))
