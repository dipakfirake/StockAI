"""
Celery application and task definitions.

Tasks:
- ingest_market_data: periodic OHLCV ingestion (every 1 min during market hours)
- evaluate_alerts: periodic alert evaluation (every 30 seconds)
- run_backtest_task: async backtest execution

Schedule:
- Only runs Mon–Fri, 09:15–15:30 IST (NSE market hours)
- Respects NSE holidays
"""

import os

from celery import Celery
from celery.schedules import crontab
from celery.signals import worker_process_shutdown, task_failure

from backend.core.config import settings

_IS_PYTEST = bool(os.getenv("PYTEST_CURRENT_TEST"))

celery_app = Celery(
    "ai_stock_research",
    broker=settings.CELERY_BROKER_URL,
    backend=settings.CELERY_RESULT_BACKEND,
    include=[
        "backend.tasks.market_tasks",
        "backend.tasks.alert_tasks",
        "backend.tasks.trading_tasks",
        "backend.tasks.swing_audit_tasks",
        "backend.tasks.maintenance_tasks",
        "backend.tasks.false_signal_analysis",
        "backend.tasks.auto_learning_tasks",
    ],
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="Asia/Kolkata",
    enable_utc=True,
    task_track_started=True,
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    worker_send_task_events=True,
    task_send_sent_event=True,
    broker_heartbeat=30,
    event_queue_expires=60,
    broker_connection_retry_on_startup=not _IS_PYTEST,
    broker_connection_max_retries=1 if _IS_PYTEST else 5,
    task_default_priority=5,
    # Note: Kombu's Redis transport sets brpop_timeout=1s and default sep='\x06\x16'.
    # Never set socket_timeout <= brpop_timeout in live mode (causes 1s BRPOP/pidbox Disconnects)
    # and keep default sep so queue bindings never collide on ':'.
    broker_transport_options={
        "max_retries": 1 if _IS_PYTEST else 3,
        "interval_start": 0,
        "interval_step": 0.2,
        "interval_max": 0.5,
        "socket_timeout": 1.0 if _IS_PYTEST else 15.0,
        "socket_connect_timeout": 1.0 if _IS_PYTEST else 2.0,
        "priority_steps": [0, 3, 6, 9],
        "queue_order_strategy": "priority",
    },
    result_backend_transport_options={
        "max_retries": 1 if _IS_PYTEST else 3,
        "interval_start": 0,
        "interval_step": 0.2,
        "interval_max": 0.5,
        "socket_timeout": 1.0 if _IS_PYTEST else 10.0,
        "socket_connect_timeout": 1.0 if _IS_PYTEST else 2.0,
    },
)

# Beat schedule — periodic tasks (priority 9 = lowest so interactive user scans preempt beat work)
celery_app.conf.beat_schedule = {
    # Data ingestion: every 3 minutes, Mon–Fri 09:15–15:30 IST
    "ingest-market-data": {
        "task": "backend.tasks.market_tasks.ingest_watchlist_stocks",
        "schedule": 180.0,  # every 3 minutes
        "options": {"expires": 160, "priority": 6},
    },
    # Alert evaluation: every 30 seconds
    "evaluate-alerts": {
        "task": "backend.tasks.alert_tasks.evaluate_all_alerts",
        "schedule": 30.0,
        "options": {"expires": 25, "priority": 3},
    },
    # Bulk Market Analysis: every 30 minutes during market hours (off-hours skipped in task when warm)
    "bulk-market-analysis": {
        "task": "backend.tasks.market_tasks.analyze_market_bulk",
        "schedule": 1800.0,  # 30 minutes
        "options": {"expires": 1700, "priority": 9},
    },
    # Periodic Sector Screener Pre-Warming: every 30 min (skips if warm or interactive scan active)
    "prewarm-nifty50-screener": {
        "task": "backend.tasks.market_tasks.run_sector_screener_task",
        "schedule": 1800.0,
        "kwargs": {"sector": "NIFTY_50", "force_refresh": True},
        "options": {"expires": 1700, "priority": 9},
    },
    # Paper Trading evaluation: every 60 seconds
    "evaluate-paper-trades": {
        "task": "backend.tasks.trading_tasks.evaluate_paper_trades",
        "schedule": 60.0,
        "options": {"expires": 55, "priority": 3},
    },
    # Daily EOD processing: 15:35 IST (Mon-Fri)
    "eod-processing": {
        "task": "backend.tasks.market_tasks.end_of_day_processing",
        "schedule": crontab(hour=10, minute=5, day_of_week="1-5"),  # 15:35 IST = 10:05 UTC
    },
    # Automated EOD Market Close Pipeline (staggered 15:40 IST / 10:10 UTC Mon-Fri after EOD snapshot):
    # 1. Fresh Swing Screener scan -> 2. Auto-catalog high-score setups -> 3. Sync 11-Day Prices & Excel
    "eod-swing-screener-and-audit-sync": {
        "task": "backend.tasks.swing_audit_tasks.run_eod_screener_and_audit_sync",
        "schedule": crontab(hour=10, minute=10, day_of_week="1-5"),
    },
    # Auto Square-off Intraday: 15:20 IST
    "square-off-intraday": {
        "task": "backend.tasks.trading_tasks.square_off_intraday",
        "schedule": crontab(hour=9, minute=50, day_of_week="1-5"),  # 15:20 IST = 09:50 UTC
    },
    # Secondary Swing Trade Audit Sync: 15:50 IST (10:20 UTC) Mon-Fri
    "sync-swing-trade-audits": {
        "task": "backend.tasks.swing_audit_tasks.sync_swing_trade_audits",
        "schedule": crontab(hour=10, minute=20, day_of_week="1-5"),
    },
    # Nightly Portable Database Snapshot + Automated DR Restore Drill: 02:30 IST (21:00 UTC)
    "nightly-db-backup-and-dr-drill": {
        "task": "backend.tasks.maintenance_tasks.run_nightly_backup_and_dr_check",
        "schedule": crontab(hour=21, minute=0),
    },
    # Daily NSE + BSE EOD Bhavcopy Archive Sync: 18:30 IST (13:00 UTC) Mon-Fri (after UDiFF FO zip publishes)
    "daily-bhavcopy-sync": {
        "task": "backend.tasks.market_tasks.sync_daily_bhavcopy_task",
        "schedule": crontab(hour=13, minute=0, day_of_week="1-5"),
        "options": {"expires": 3600, "priority": 9},
    },
    # Pre-warm top 2 liquid F&O option chains every 2m during market hours (U-172)
    "prewarm-top-fno-chains": {
        "task": "backend.tasks.market_tasks.prewarm_top_fno_chains",
        "schedule": crontab(minute="*/2", hour="3-10", day_of_week="1-5"),
        "options": {"expires": 90, "priority": 9},
    },
    # Closed-loop PredictionArchive outcome evaluation at 16:30 IST (11:00 UTC) Mon-Fri (U-107)
    "false-signal-daily-audit": {
        "task": "backend.tasks.false_signal_analysis.analyze_predictions",
        "schedule": crontab(hour=11, minute=0, day_of_week="1-5"),
        "options": {"expires": 3600, "priority": 9},
    },
    # Closed-loop Bayesian Queue B autotune & live health auto-recovery: 18:45 IST (13:15 UTC) Mon-Fri
    "daily-bayesian-queue-b-and-recovery": {
        "task": "backend.tasks.auto_learning_tasks.daily_bayesian_autotune_and_recovery",
        "schedule": crontab(hour=13, minute=15, day_of_week="1-5"),
        "options": {"expires": 3600, "priority": 9},
    },
    # Weekend off-hours Gated LightGBM/Calibrator Retrain: Sunday 02:00 IST (Saturday 20:30 UTC)
    "weekly-gated-ensemble-retrain": {
        "task": "backend.tasks.auto_learning_tasks.weekly_gated_ensemble_retrain",
        "schedule": crontab(hour=20, minute=30, day_of_week="6"),
        "options": {"expires": 7200, "priority": 9},
    },
}


@task_failure.connect
def _on_celery_task_failure(sender=None, task_id=None, exception=None, args=None, kwargs=None, traceback=None, einfo=None, **extra):
    """Capture background Celery task crashes directly into Admin Failure & Error Log Hub."""
    try:
        from backend.services.admin_alerts_service import record_captured_log, schedule_admin_alert_nonblocking

        task_name = getattr(sender, "name", None) or str(sender or "celery.task")
        err_str = f"{type(exception).__name__}: {exception}" if exception else "Unknown Celery failure"
        tb_str = str(getattr(einfo, "traceback", "") or "")
        record_captured_log(
            level="ERROR",
            logger_name="celery.worker",
            message=f"Task {task_name} ({task_id}) failed: {err_str}",
            traceback_text=tb_str,
            module_func=task_name,
        )
        schedule_admin_alert_nonblocking(
            category="CELERY_FAILURE",
            subsystem="CELERY",
            severity="CRITICAL",
            title=f"Celery Task Failed: {task_name}",
            detail=f"Task ID: {task_id}\nError: {err_str}\n{tb_str[:800]}".strip(),
            suggested_action="Inspect Celery Worker logs & Flower dashboard for worker saturation or upstream errors.",
            trace_id=str(task_id) if task_id else None,
            metadata={"task_name": task_name, "error": err_str},
        )
    except Exception:
        pass


@worker_process_shutdown.connect
def _on_celery_worker_shutdown(**kwargs):
    """Dispose persistent worker event loop, Redis pools, and DB engine on exit."""
    try:
        from backend.core.celery_async import close_worker_loops
        close_worker_loops()
    except Exception:
        pass
