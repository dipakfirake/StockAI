"""Database connection — SQLAlchemy async engine + session factory."""

from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase
from backend.core.config import settings

import os
import sys
from sqlalchemy.pool import NullPool

is_celery = "celery" in sys.argv[0] or "celery" in sys.modules
is_pytest = "pytest" in sys.modules or bool(os.environ.get("PYTEST_CURRENT_TEST"))

engine_kwargs = {
    "echo": settings.DEBUG,
    "pool_pre_ping": True,
    "pool_recycle": 300,
}
if is_celery or is_pytest:
    engine_kwargs["poolclass"] = NullPool
else:
    engine_kwargs["pool_size"] = settings.DATABASE_POOL_SIZE
    engine_kwargs["max_overflow"] = settings.DATABASE_MAX_OVERFLOW
    engine_kwargs["pool_timeout"] = 8.0

import urllib.parse


def get_async_db_url(url: str) -> str:
    """Ensure database URL uses postgresql+asyncpg driver and adapts query params for asyncpg."""
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql+asyncpg://", 1)
    elif url.startswith("postgresql://") and not url.startswith("postgresql+asyncpg://"):
        url = url.replace("postgresql://", "postgresql+asyncpg://", 1)
    
    parsed = urllib.parse.urlsplit(url)
    if parsed.query:
        query_params = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        # asyncpg takes 'ssl', not 'sslmode', and does not support 'channel_binding'
        filtered_params = [
            ("ssl" if k == "sslmode" else k, v)
            for k, v in query_params
            if k != "channel_binding"
        ]
        new_query = urllib.parse.urlencode(filtered_params)
        url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, new_query, parsed.fragment))

    return url

db_url = get_async_db_url(settings.DATABASE_URL)
if "sqlite" not in db_url.lower():
    engine_kwargs["connect_args"] = {
        "timeout": 5.0,
        "command_timeout": 8.0,
    }
engine = create_async_engine(
    db_url,
    **engine_kwargs
)

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
    autocommit=False,
)


class Base(DeclarativeBase):
    """Base class for all SQLAlchemy models."""
    pass


async def get_db() -> AsyncSession:
    """FastAPI dependency — yields an async DB session."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


async def create_db_tables():
    """Create all tables on startup (use Alembic for production migrations)."""
    try:
        import backend.models  # noqa: F401
        async with engine.begin() as conn:
            # Create all tables first
            await conn.run_sync(Base.metadata.create_all)
            
            # Ensure columns exist on users table for existing databases
            from sqlalchemy import text
            await conn.execute(text("""
                DO $$
                BEGIN
                    IF EXISTS (SELECT FROM information_schema.tables WHERE table_name = 'users') THEN
                        ALTER TABLE users ADD COLUMN IF NOT EXISTS is_admin BOOLEAN DEFAULT FALSE;
                        ALTER TABLE users ADD COLUMN IF NOT EXISTS totp_secret_encrypted VARCHAR(512);
                        ALTER TABLE users ADD COLUMN IF NOT EXISTS totp_enabled BOOLEAN DEFAULT FALSE;
                        ALTER TABLE users ADD COLUMN IF NOT EXISTS totp_recovery_hashes TEXT;
                        ALTER TABLE users ADD COLUMN IF NOT EXISTS token_version INTEGER DEFAULT 1;
                        ALTER TABLE users ADD COLUMN IF NOT EXISTS pro_status VARCHAR(50) DEFAULT 'NONE';
                        ALTER TABLE users ADD COLUMN IF NOT EXISTS pro_requested_at TIMESTAMPTZ;
                        ALTER TABLE users ADD COLUMN IF NOT EXISTS pro_approved_by VARCHAR(255);
                        ALTER TABLE users ADD COLUMN IF NOT EXISTS payment_reference VARCHAR(255);
                        ALTER TABLE users ADD COLUMN IF NOT EXISTS payment_method VARCHAR(50);
                    END IF;

                    IF EXISTS (SELECT FROM information_schema.tables WHERE table_name = 'swing_trade_audits') THEN
                        ALTER TABLE swing_trade_audits ADD COLUMN IF NOT EXISTS sector VARCHAR(60);
                        ALTER TABLE swing_trade_audits ADD COLUMN IF NOT EXISTS macro_regime VARCHAR(32);
                        ALTER TABLE swing_trade_audits ADD COLUMN IF NOT EXISTS target_1 NUMERIC(12, 4);
                        ALTER TABLE swing_trade_audits ADD COLUMN IF NOT EXISTS target_2 NUMERIC(12, 4);
                        ALTER TABLE swing_trade_audits ADD COLUMN IF NOT EXISTS target_3 NUMERIC(12, 4);
                        ALTER TABLE swing_trade_audits ADD COLUMN IF NOT EXISTS reward_to_risk NUMERIC(8, 2);
                        ALTER TABLE swing_trade_audits ADD COLUMN IF NOT EXISTS total_score NUMERIC(6, 2);
                        ALTER TABLE swing_trade_audits ADD COLUMN IF NOT EXISTS allocated_capital NUMERIC(14, 2) DEFAULT 100000.00;
                        ALTER TABLE swing_trade_audits ADD COLUMN IF NOT EXISTS dynamic_stop_loss NUMERIC(12, 4);
                        ALTER TABLE swing_trade_audits ADD COLUMN IF NOT EXISTS tranche_2_active BOOLEAN DEFAULT FALSE;
                        ALTER TABLE swing_trade_audits ADD COLUMN IF NOT EXISTS tranche_2_buy_price NUMERIC(12, 4);
                        ALTER TABLE swing_trade_audits ADD COLUMN IF NOT EXISTS tranche_2_stop_loss NUMERIC(12, 4);
                        ALTER TABLE swing_trade_audits ADD COLUMN IF NOT EXISTS ratchet_stage VARCHAR(40) DEFAULT 'INITIAL';
                        ALTER TABLE swing_trade_audits ADD COLUMN IF NOT EXISTS highest_price_recorded NUMERIC(12, 4);
                        ALTER TABLE swing_trade_audits ADD COLUMN IF NOT EXISTS user_bought BOOLEAN DEFAULT FALSE;
                        ALTER TABLE swing_trade_audits ADD COLUMN IF NOT EXISTS user_buy_price NUMERIC(12, 4);
                        ALTER TABLE swing_trade_audits ADD COLUMN IF NOT EXISTS user_buy_time TIMESTAMPTZ;
                        ALTER TABLE swing_trade_audits ADD COLUMN IF NOT EXISTS fill_confirmed BOOLEAN DEFAULT TRUE;

                        DELETE FROM swing_trade_audits a
                        USING swing_trade_audits b
                        WHERE a.cycle_id IS NOT NULL
                          AND a.cycle_id = b.cycle_id
                          AND a.symbol = b.symbol
                          AND (
                              (a.user_bought::int < b.user_bought::int)
                              OR (a.user_bought = b.user_bought AND a.ctid > b.ctid)
                          );
                        CREATE UNIQUE INDEX IF NOT EXISTS uq_swing_audit_cycle_symbol
                            ON swing_trade_audits (cycle_id, symbol)
                            WHERE cycle_id IS NOT NULL;
                    END IF;

                    IF EXISTS (SELECT FROM information_schema.tables WHERE table_name = 'swing_trade_audit_prices') THEN
                        ALTER TABLE swing_trade_audit_prices ADD COLUMN IF NOT EXISTS dynamic_sl_day NUMERIC(12, 4);
                        ALTER TABLE swing_trade_audit_prices ADD COLUMN IF NOT EXISTS atr_value NUMERIC(12, 4);
                        ALTER TABLE swing_trade_audit_prices ADD COLUMN IF NOT EXISTS ratchet_event VARCHAR(40);
                    END IF;

                    IF EXISTS (SELECT FROM information_schema.tables WHERE table_name = 'swing_trade_audit_cycles') THEN
                        ALTER TABLE swing_trade_audit_cycles ADD COLUMN IF NOT EXISTS excel_file_path VARCHAR(500);
                        ALTER TABLE swing_trade_audit_cycles ADD COLUMN IF NOT EXISTS total_gain_loss_pct NUMERIC(8, 2) DEFAULT 0.00;
                        ALTER TABLE swing_trade_audit_cycles ADD COLUMN IF NOT EXISTS total_pnl_rupees NUMERIC(14, 2) DEFAULT 0.00;
                    END IF;

                    IF EXISTS (SELECT FROM information_schema.tables WHERE table_name = 'paper_trades') THEN
                        ALTER TABLE paper_trades ALTER COLUMN symbol TYPE VARCHAR(64);
                        ALTER TABLE paper_trades ALTER COLUMN product_type TYPE VARCHAR(16);
                        ALTER TABLE paper_trades ADD COLUMN IF NOT EXISTS target_1 NUMERIC(12, 4);
                        ALTER TABLE paper_trades ADD COLUMN IF NOT EXISTS target_2 NUMERIC(12, 4);
                        ALTER TABLE paper_trades ADD COLUMN IF NOT EXISTS target_3 NUMERIC(12, 4);
                        ALTER TABLE paper_trades ADD COLUMN IF NOT EXISTS initial_stop_loss NUMERIC(12, 4);
                        ALTER TABLE paper_trades ADD COLUMN IF NOT EXISTS highest_price_recorded NUMERIC(12, 4);
                        ALTER TABLE paper_trades ADD COLUMN IF NOT EXISTS lowest_price_recorded NUMERIC(12, 4);
                        ALTER TABLE paper_trades ADD COLUMN IF NOT EXISTS ratchet_stage VARCHAR(40) DEFAULT 'INITIAL';
                        ALTER TABLE paper_trades ADD COLUMN IF NOT EXISTS trailing_enabled BOOLEAN DEFAULT TRUE;
                        ALTER TABLE paper_trades ADD COLUMN IF NOT EXISTS closed_by VARCHAR(30);
                        ALTER TABLE paper_trades ADD COLUMN IF NOT EXISTS exit_reason VARCHAR(60);
                        ALTER TABLE paper_trades ADD COLUMN IF NOT EXISTS macro_regime VARCHAR(32);
                        ALTER TABLE paper_trades ADD COLUMN IF NOT EXISTS instrument_type VARCHAR(16) DEFAULT 'EQUITY';
                        ALTER TABLE paper_trades ADD COLUMN IF NOT EXISTS underlying VARCHAR(30);
                        ALTER TABLE paper_trades ADD COLUMN IF NOT EXISTS expiry_date DATE;
                        ALTER TABLE paper_trades ADD COLUMN IF NOT EXISTS strike_price NUMERIC(12, 2);
                        ALTER TABLE paper_trades ADD COLUMN IF NOT EXISTS option_type VARCHAR(4);
                        ALTER TABLE paper_trades ADD COLUMN IF NOT EXISTS lot_size INTEGER DEFAULT 1;
                        ALTER TABLE paper_trades ADD COLUMN IF NOT EXISTS lots INTEGER DEFAULT 1;
                        ALTER TABLE paper_trades ADD COLUMN IF NOT EXISTS margin_blocked NUMERIC(14, 2);
                        ALTER TABLE paper_trades ADD COLUMN IF NOT EXISTS basket_id UUID;
                        ALTER TABLE paper_trades ADD COLUMN IF NOT EXISTS strategy_name VARCHAR(80);
                        CREATE INDEX IF NOT EXISTS ix_paper_trades_underlying ON paper_trades (underlying);
                        CREATE INDEX IF NOT EXISTS ix_paper_trades_basket_id ON paper_trades (basket_id);
                    END IF;

                    IF EXISTS (SELECT FROM information_schema.tables WHERE table_name = 'option_iv_history') THEN
                        ALTER TABLE option_iv_history ADD COLUMN IF NOT EXISTS skew_25d DOUBLE PRECISION;
                        ALTER TABLE option_iv_history ADD COLUMN IF NOT EXISTS term_spread DOUBLE PRECISION;
                    END IF;

                    IF EXISTS (SELECT FROM information_schema.tables WHERE table_name = 'notifications') THEN
                        ALTER TABLE notifications ADD COLUMN IF NOT EXISTS category VARCHAR(40) DEFAULT 'GENERAL';
                        ALTER TABLE notifications ADD COLUMN IF NOT EXISTS symbol VARCHAR(30);
                        ALTER TABLE notifications ADD COLUMN IF NOT EXISTS trade_id VARCHAR(64);
                        ALTER TABLE notifications ADD COLUMN IF NOT EXISTS metadata_json TEXT;
                        ALTER TABLE notifications ADD COLUMN IF NOT EXISTS is_seen BOOLEAN;
                        UPDATE notifications SET is_seen = COALESCE(is_read, FALSE) WHERE is_seen IS NULL;
                        ALTER TABLE notifications ALTER COLUMN is_seen SET DEFAULT FALSE;
                        ALTER TABLE notifications ADD COLUMN IF NOT EXISTS seen_at TIMESTAMPTZ;
                        ALTER TABLE notifications ADD COLUMN IF NOT EXISTS read_at TIMESTAMPTZ;
                    END IF;

                    IF EXISTS (SELECT FROM information_schema.tables WHERE table_name = 'stocks') THEN
                        ALTER TABLE stocks ADD COLUMN IF NOT EXISTS bse_scrip_code VARCHAR(20);
                        ALTER TABLE stocks ADD COLUMN IF NOT EXISTS series VARCHAR(10);
                        ALTER TABLE stocks ADD COLUMN IF NOT EXISTS last_close DOUBLE PRECISION;
                        ALTER TABLE stocks ADD COLUMN IF NOT EXISTS delivery_pct DOUBLE PRECISION;
                        ALTER TABLE stocks ADD COLUMN IF NOT EXISTS avg_turnover_cr DOUBLE PRECISION;
                        ALTER TABLE stocks ADD COLUMN IF NOT EXISTS last_bhavcopy_date VARCHAR(10);
                        ALTER TABLE stocks ADD COLUMN IF NOT EXISTS delivery_qty BIGINT;
                        ALTER TABLE stocks ADD COLUMN IF NOT EXISTS delivery_value_rs DOUBLE PRECISION;
                        ALTER TABLE stocks ADD COLUMN IF NOT EXISTS surveillance_stage VARCHAR(20);
                        ALTER TABLE stocks ADD COLUMN IF NOT EXISTS is_t2t BOOLEAN DEFAULT FALSE;
                        ALTER TABLE stocks ADD COLUMN IF NOT EXISTS fno_lot_size INTEGER;
                        ALTER TABLE stocks ADD COLUMN IF NOT EXISTS next_earnings_date VARCHAR(10);
                        CREATE INDEX IF NOT EXISTS ix_stocks_isin ON stocks (isin);
                        CREATE INDEX IF NOT EXISTS ix_stocks_bse_scrip_code ON stocks (bse_scrip_code);
                        CREATE INDEX IF NOT EXISTS ix_stocks_last_bhavcopy_date ON stocks (last_bhavcopy_date);
                    END IF;

                    IF EXISTS (SELECT FROM information_schema.tables WHERE table_name = 'candles') THEN
                        CREATE INDEX IF NOT EXISTS ix_candles_tf_ts_symbol ON candles (timeframe, timestamp, symbol);
                    END IF;

                    IF EXISTS (SELECT FROM information_schema.tables WHERE table_name = 'alerts') THEN
                        ALTER TABLE alerts ADD COLUMN IF NOT EXISTS asset_category VARCHAR(20) DEFAULT 'EQUITY';
                        UPDATE alerts SET asset_category = 'EQUITY' WHERE asset_category IS NULL;
                        CREATE INDEX IF NOT EXISTS ix_alerts_asset_category ON alerts (asset_category);
                    END IF;
                END $$;
            """))

            # Now create TimescaleDB hypertable for candles if it doesn't exist
            # We catch exceptions gracefully in case it's already a hypertable or TimescaleDB isn't installed
            try:
                await conn.execute(text(
                    "SELECT create_hypertable('candles', 'timestamp', if_not_exists => TRUE, migrate_data => TRUE);"
                ))
            except Exception:
                # Depending on the DB, this might fail if Timescale isn't installed.
                pass

            # Stamp/reconcile Alembic schema baseline so future versioned migrations never collide
            try:
                from backend.core.migrations import ensure_baseline_stamped_or_upgraded
                await ensure_baseline_stamped_or_upgraded(conn)
            except Exception:
                pass

        # One-time idempotent remediation closing pre-upgrade admin alerts/sentinel incidents cleanly
        try:
            from datetime import datetime, timezone
            from sqlalchemy import select, update
            from backend.models.settings import SystemSettings
            from backend.models.admin_alert_event import AdminAlertEvent
            from backend.models.sentinel_incident import SentinelIncident

            async with AsyncSessionLocal() as rem_db:
                flag_row = (
                    await rem_db.execute(
                        select(SystemSettings).where(SystemSettings.key == "remediation_alerts_resolved_20261128")
                    )
                ).scalars().first()
                if not flag_row:
                    now_utc = datetime.now(timezone.utc)
                    await rem_db.execute(
                        update(AdminAlertEvent)
                        .where((AdminAlertEvent.status != "RESOLVED") | (AdminAlertEvent.status.is_(None)))
                        .values(
                            status="RESOLVED",
                            is_seen=True,
                            is_read=True,
                            resolved_at=now_utc,
                            resolved_by="System Remediation",
                        )
                    )
                    await rem_db.execute(
                        update(SentinelIncident)
                        .where((SentinelIncident.status != "RESOLVED") | (SentinelIncident.status.is_(None)))
                        .values(
                            status="RESOLVED",
                            resolved_at=now_utc,
                            resolved_by="System Remediation",
                        )
                    )
                    wm_row = (
                        await rem_db.execute(
                            select(SystemSettings).where(SystemSettings.key == "sentinel_security_watermark")
                        )
                    ).scalars().first()
                    if wm_row:
                        wm_row.value = now_utc.isoformat()
                    else:
                        rem_db.add(
                            SystemSettings(
                                key="sentinel_security_watermark",
                                value=now_utc.isoformat(),
                                value_type="string",
                                description="Sentinel security audit log resolved watermark",
                            )
                        )
                    rem_db.add(
                        SystemSettings(
                            key="remediation_alerts_resolved_20261128",
                            value="done",
                            value_type="string",
                            description="One-time marker confirming legacy pre-fix alerts were marked resolved",
                        )
                    )
                    await rem_db.commit()
        except Exception:
            pass
    except Exception as e:
        import logging
        logging.getLogger(__name__).warning(f"⚠️ [Database] Connection check deferred: {e}")
