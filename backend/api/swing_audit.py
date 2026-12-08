"""FastAPI router for the 11-Day Swing Trade Audit System."""

import os
from datetime import date, datetime, timezone
from typing import Optional, List, Dict, Any
from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.core.logging_config import get_logger
from backend.core.database import get_db
from backend.core.auth import get_current_user
from backend.api.admin import require_admin
from backend.models.user import User
from backend.models.swing_audit import SwingTradeAuditCycle
from backend.services.swing_audit_service import swing_audit_service, get_audit_dir

logger = get_logger(__name__)

router = APIRouter(prefix="/swing-audit", tags=["Swing Trade Audit"])


class TrackSwingAuditRequest(BaseModel):
    symbol: str = Field(..., description="Stock symbol (e.g. POWERGRID, RELIANCE)")
    buy_price: float = Field(..., gt=0, description="Entry / CMP price")
    target_price: float = Field(..., gt=0, description="Target price (T2)")
    stop_loss: float = Field(..., gt=0, description="Stop loss level")
    target_1: Optional[float] = None
    target_2: Optional[float] = None
    target_3: Optional[float] = None
    reward_to_risk: Optional[float] = None
    total_score: Optional[float] = None
    company_name: Optional[str] = None
    sector: Optional[str] = None
    entry_type: Optional[str] = None
    recommendation_date: Optional[date] = None
    allocated_capital: float = Field(100000.0, description="Capital allocation in ₹ for PnL tracking")
    user_bought: bool = Field(False, description="Whether user explicitly executed/bought this recommendation")
    user_buy_price: Optional[float] = Field(None, description="Actual price at which user bought the stock")
    notes: Optional[str] = None


@router.post("/track")
async def track_swing_recommendation(
    req: TrackSwingAuditRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Catalog a stock recommendation from Swing Trade Analysis into the 11-Day Audit Ledger.
    """
    try:
        trade_plan = {
            "entry_price": req.buy_price,
            "target_price": req.target_price,
            "stop_loss": req.stop_loss,
            "target_1": req.target_1,
            "target_2": req.target_2 or req.target_price,
            "target_3": req.target_3,
            "reward_to_risk": req.reward_to_risk or 2.0,
            "entry_type": req.entry_type,
        }
        audit = await swing_audit_service.track_swing_trade(
            db=db,
            symbol=req.symbol,
            trade_plan=trade_plan,
            company_name=req.company_name,
            sector=req.sector,
            recommendation_date=req.recommendation_date,
            total_score=req.total_score,
            allocated_capital=req.allocated_capital,
            user_bought=req.user_bought,
            user_buy_price=req.user_buy_price,
            notes=req.notes
        )
        return {
            "status": "success",
            "message": f"Successfully cataloged {audit.symbol} into 11-Day Swing Audit",
            "audit_id": str(audit.id),
            "symbol": audit.symbol,
            "buy_price": float(audit.buy_price),
            "user_bought": audit.user_bought,
            "user_buy_price": float(audit.user_buy_price) if audit.user_buy_price is not None else None,
            "target_price": float(audit.target_price),
            "stop_loss": float(audit.stop_loss),
            "status_code": audit.status
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to track swing audit: {e}")


@router.get("/current-cycle")
async def get_current_audit_cycle(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Retrieve live status and scorecard of the active 11-day audit cycle.
    """
    try:
        data = await swing_audit_service.get_cycle_summary(db)
        return data
    except Exception as e:
        logger.error(f"Failed to load audit cycle: {e}", exc_info=True)
        return {"cycle": None, "trades": []}


@router.post("/sync")
async def sync_audit_prices(
    run_scan: bool = Query(False, description="If True, runs fresh Swing Screener scan before price sync"),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """
    Evaluate daily price milestones (Day 1..11), check Stop Loss and Target hits,
    update booked PnL, and refresh the Excel report file.
    If run_scan=True, runs fresh market scan via Swing Screener and catalogs qualifying setups first.
    """
    try:
        cataloged_count = 0
        if run_scan:
            try:
                from backend.services.screener import ScreenerService
                # Use cached multi-sector screener results (force_refresh=False) to prevent blocking HTTP freezes
                screener_data = await ScreenerService.run_all_sectors_screener(force_refresh=False, min_score=70.0)
                buy_candidates = screener_data.get("buy_stocks", []) if isinstance(screener_data, dict) else []

                # Fallback to individual sector caches if aggregated cache is empty
                if not buy_candidates:
                    from backend.core.cache import cache_get
                    from backend.services.screener import SECTOR_UNIVERSES
                    for sec in SECTOR_UNIVERSES.keys():
                        cached_sec = await cache_get(f"screener_results_{sec}")
                        if cached_sec and isinstance(cached_sec, dict):
                            buy_candidates.extend(cached_sec.get("buy_stocks", []))

                seen_syms = set()
                for item in buy_candidates:
                    score = float(item.get("total_score", 0.0) or 0.0)
                    plan = item.get("trade_plan")
                    sym = item.get("symbol")
                    if sym and sym not in seen_syms and score >= 70.0 and plan:
                        seen_syms.add(sym)
                        try:
                            await swing_audit_service.track_swing_trade(
                                db=db,
                                symbol=sym,
                                trade_plan=plan,
                                company_name=item.get("name") or sym,
                                total_score=score,
                                sector=item.get("sector")
                            )
                            cataloged_count += 1
                        except Exception:
                            pass
            except Exception as scan_err:
                logger.warning(f"Error cataloging cached screener buys in sync: {scan_err}")

        res = await swing_audit_service.update_daily_prices(db)
        if isinstance(res, dict):
            res["cataloged_count"] = cataloged_count
        return res
    except Exception as e:
        logger.error(f"Failed to sync audit prices: {e}", exc_info=True)
        return {
            "status": "partial_success",
            "message": f"Sync completed with warning: {str(e)}",
            "updated_count": 0
        }


@router.post("/recalculate")
async def recalculate_audit_ledger(
    reset_exited: bool = Query(True, description="If True, resets prematurely stopped trades to re-evaluate with chronological isolation"),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """
    Recalculates the active audit ledger from scratch using chronological state isolation.
    Eliminates phantom losses and lookahead bias stopouts.
    """
    try:
        res = await swing_audit_service.recalculate_active_cycle(db, reset_exited=reset_exited)
        return res
    except Exception as e:
        logger.error(f"Failed to recalculate audit cycle: {e}", exc_info=True)
        return {
            "status": "error",
            "message": f"Recalculation error: {str(e)}"
        }


@router.api_route("/download-latest", methods=["GET", "HEAD"])
async def download_latest_audit_excel(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Download the latest 11-day audit Excel workbook (.xlsx) with formatting and formulas.
    Always generates an up-to-date workbook directly from active database state before streaming.
    Streams file bytes directly with dynamic timestamped filename and anti-cache headers.
    Supports HEAD method for uptime monitors, curl -I, and health probes.
    """
    from fastapi.responses import Response
    try:
        cycle = await swing_audit_service.get_or_create_active_cycle(db)
        if not cycle:
            raise HTTPException(status_code=404, detail="No active swing audit cycle found.")

        cycle_id = cycle.id
        from_date_str = str(cycle.from_date)
        to_date_str = str(cycle.to_date)
        cycle_num = int(getattr(cycle, "cycle_number", 1) or 1)
        cached_excel_path = getattr(cycle, "excel_file_path", None)

        # Fast direct generation of workbook directly from active database state (zero lazy loads)
        excel_path_obj = await swing_audit_service.generate_excel_workbook(db, cycle_id)
        excel_path = str(excel_path_obj) if excel_path_obj else None

        # Check existing cycle.excel_file_path if generator returned None
        if not excel_path or not os.path.exists(excel_path):
            if cached_excel_path and os.path.exists(cached_excel_path):
                excel_path = cached_excel_path

        # Defensive fallback: check target filename directly in audit directory
        if not excel_path or not os.path.exists(excel_path):
            fname_fallback = f"Swing_Trade_Audit_{from_date_str}_to_{to_date_str}.xlsx"
            fallback_file = get_audit_dir() / fname_fallback
            if fallback_file.exists():
                excel_path = str(fallback_file)

        if not excel_path or not os.path.exists(excel_path):
            raise HTTPException(
                status_code=404,
                detail=f"Audit Excel file for cycle {cycle_num} ({from_date_str} to {to_date_str}) could not be generated or found."
            )

        # Read file bytes directly into memory and return as a streaming Response.
        with open(excel_path, "rb") as f:
            file_bytes = f.read()

        now_tag = datetime.now(timezone.utc).strftime("%d-%b-%Y_%H%MUTC")
        download_filename = f"Swing_Trade_Audit_Cycle_{cycle_num}_({now_tag}).xlsx"

        content_to_send = b"" if request.method == "HEAD" else file_bytes
        return Response(
            content=content_to_send,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={
                "Content-Disposition": f'attachment; filename="{download_filename}"',
                "Content-Length": str(len(file_bytes)),
                "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                "Pragma": "no-cache",
                "Expires": "0",
            }
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error serving latest audit Excel workbook: {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=f"Failed to generate or retrieve swing audit Excel workbook: {str(e)}"
        )


@router.get("/download-latest-file")
async def download_latest_file_direct(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Direct browser link endpoint for downloading the active 11-day audit spreadsheet.
    Allows native <a href="..." download> interaction bypassing client-side JavaScript Blobs.
    """
    return await download_latest_audit_excel(request=request, db=db, current_user=current_user)


@router.get("/files")
async def list_audit_files(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    List all available 11-day audit cycle Excel workbooks, both active and historical archives.
    """
    try:
        cycles_stmt = select(SwingTradeAuditCycle).order_by(SwingTradeAuditCycle.cycle_number.desc())
        cycles = (await db.execute(cycles_stmt)).scalars().all()

        audit_dir = get_audit_dir()
        existing_disk_files = {}
        if audit_dir.exists():
            for f in audit_dir.glob("*.xlsx"):
                try:
                    stat = f.stat()
                    existing_disk_files[f.name] = {
                        "size_bytes": stat.st_size,
                        "modified_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat()
                    }
                except Exception:
                    pass

        results = []
        seen_filenames = set()

        for c in cycles:
            filename = (
                Path(c.excel_file_path).name
                if c.excel_file_path
                else f"Swing_Trade_Audit_{c.from_date}_to_{c.to_date}.xlsx"
            )
            seen_filenames.add(filename)
            disk_info = existing_disk_files.get(filename, {})
            file_exists = bool(disk_info) or bool(c.excel_file_path and os.path.exists(c.excel_file_path))

            from_dt_str = c.from_date.isoformat() if hasattr(c.from_date, "isoformat") else str(c.from_date)
            to_dt_str = c.to_date.isoformat() if hasattr(c.to_date, "isoformat") else str(c.to_date)

            results.append({
                "cycle_id": str(c.id),
                "cycle_number": c.cycle_number,
                "from_date": from_dt_str,
                "to_date": to_dt_str,
                "status": c.status or "ACTIVE",
                "total_trades": c.total_trades or 0,
                "win_trades": c.win_trades or 0,
                "loss_trades": c.loss_trades or 0,
                "win_rate": float(c.win_rate or 0.0),
                "total_gain_loss_pct": float(c.total_gain_loss_pct or 0.0),
                "total_pnl_rupees": float(c.total_pnl_rupees or 0.0),
                "filename": filename,
                "file_exists": file_exists,
                "size_bytes": disk_info.get("size_bytes", 0),
                "modified_at": disk_info.get("modified_at"),
                "download_url": f"/api/swing-audit/download/{filename}"
            })

        # Add any uncataloged Excel files found in the directory
        for fname, dinfo in existing_disk_files.items():
            if fname not in seen_filenames:
                results.append({
                    "cycle_id": None,
                    "cycle_number": 0,
                    "from_date": "Historical",
                    "to_date": "Archive",
                    "status": "COMPLETED",
                    "total_trades": 0,
                    "win_trades": 0,
                    "loss_trades": 0,
                    "win_rate": 0.0,
                    "total_gain_loss_pct": 0.0,
                    "total_pnl_rupees": 0.0,
                    "filename": fname,
                    "file_exists": True,
                    "size_bytes": dinfo.get("size_bytes", 0),
                    "modified_at": dinfo.get("modified_at"),
                    "download_url": f"/api/swing-audit/download/{fname}"
                })

        return {"files": results, "count": len(results)}
    except Exception as e:
        logger.error(f"Failed to list audit files: {e}", exc_info=True)
        return {"files": [], "count": 0}


@router.get("/download/{filename}")
async def download_specific_audit_excel(
    filename: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Download a specific 11-day audit Excel workbook by its file name.
    Strictly verifies filename to prevent path traversal.
    """
    try:
        safe_name = os.path.basename(filename)
        if not safe_name.endswith(".xlsx"):
            raise HTTPException(status_code=400, detail="Invalid file type. Only .xlsx files allowed.")

        audit_dir = get_audit_dir()
        file_path = (audit_dir / safe_name).resolve()

        # Prevent path traversal outside audit_dir
        try:
            if not str(file_path).startswith(str(audit_dir.resolve())):
                raise HTTPException(status_code=403, detail="Access denied.")
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(status_code=403, detail="Invalid path.")

        # 1. If file already exists on disk (archived past audit or previously generated), serve it directly
        if file_path.exists():
            pass
        else:
            # 2. Check if requested file matches a cycle in DB that needs to be generated on demand
            cycle_stmt = select(SwingTradeAuditCycle).where(
                SwingTradeAuditCycle.excel_file_path.ilike(f"%{safe_name}%")
            )
            matching_cycle = (await db.execute(cycle_stmt)).scalars().first()
            if matching_cycle:
                gen_path = await swing_audit_service.generate_excel_workbook(db, matching_cycle.id)
                if gen_path and gen_path.exists():
                    file_path = gen_path
            elif any(k in safe_name.lower() for k in ("active", "current", "latest")):
                # Explicit fallback only if client requested active/current/latest
                active_cycle_stmt = select(SwingTradeAuditCycle).where(SwingTradeAuditCycle.status == "ACTIVE").order_by(SwingTradeAuditCycle.cycle_number.desc())
                active_cycle = (await db.execute(active_cycle_stmt)).scalars().first()
                if active_cycle:
                    gen_path = await swing_audit_service.generate_excel_workbook(db, active_cycle.id)
                    if gen_path and gen_path.exists():
                        file_path = gen_path

        if not file_path.exists():
            raise HTTPException(status_code=404, detail=f"Audit file '{safe_name}' not found.")

        with open(file_path, "rb") as f:
            file_bytes = f.read()

        from fastapi.responses import Response
        return Response(
            content=file_bytes,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={
                "Content-Disposition": f'attachment; filename="{safe_name}"',
                "Content-Length": str(len(file_bytes)),
                "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                "Pragma": "no-cache",
                "Expires": "0",
            }
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error serving audit Excel workbook '{filename}': {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=f"Failed to download audit file: {str(e)}"
        )


@router.post("/cycle/rollover")
async def rollover_audit_cycle(
    square_off_remaining: bool = Query(True, description="If True, squares off remaining IN_PROGRESS trades at latest close prices"),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """
    Formally completes and archives the active 11-day audit cycle (e.g. Cycle #1),
    freezes the final audited scorecard into a permanent .xlsx archive file,
    and initializes the next cycle (e.g. Cycle #2) with status 'ACTIVE'.
    """
    try:
        res = await swing_audit_service.rollover_to_next_cycle(db, square_off_remaining=square_off_remaining)
        return res
    except Exception as e:
        logger.error(f"Failed to rollover audit cycle: {e}", exc_info=True)
        return {
            "status": "error",
            "message": f"Cycle rollover error: {str(e)}"
        }

