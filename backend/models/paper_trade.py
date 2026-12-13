"""Paper Trade model — virtual order simulation. No real money, no broker."""

import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING
from sqlalchemy import String, Integer, Boolean, Date, DateTime, Numeric, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.dialects.postgresql import UUID

from backend.core.database import Base

if TYPE_CHECKING:
    from backend.models.user import User


class PaperTrade(Base):
    """
    Simulated trade. Never connected to a real broker.
    Slippage and commission are applied to reflect realistic PnL.
    """
    __tablename__ = "paper_trades"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    direction: Mapped[str] = mapped_column(String(5), nullable=False)       # BUY, SELL
    order_type: Mapped[str] = mapped_column(String(10), default="MARKET")   # MARKET, LIMIT, SL, SL_LIMIT
    product_type: Mapped[str] = mapped_column(String(16), default="INTRADAY") # INTRADAY, DELIVERY, NRML, MIS
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)

    # Multi-leg & F&O metadata (Phase 2 U-169)
    instrument_type: Mapped[str] = mapped_column(String(16), default="EQUITY")  # EQUITY, OPT_CE, OPT_PE, FUT
    underlying: Mapped[str | None] = mapped_column(String(30), nullable=True, index=True)
    expiry_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    strike_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    option_type: Mapped[str | None] = mapped_column(String(4), nullable=True)   # CE, PE, XX
    lot_size: Mapped[int] = mapped_column(Integer, default=1)
    lots: Mapped[int] = mapped_column(Integer, default=1)
    margin_blocked: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)
    basket_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True, index=True)
    strategy_name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    
    # Order prices
    limit_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    stop_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    target_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    stop_loss: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    
    # Progressive Coupled Ratchet T1 -> T2 -> T3 Trailing Stop-Loss tracking
    target_1: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    target_2: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    target_3: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    initial_stop_loss: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    highest_price_recorded: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    lowest_price_recorded: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    ratchet_stage: Mapped[str] = mapped_column(String(40), default="INITIAL")  # INITIAL, BREAKEVEN_LOCKED, T2_RATCHET_ACTIVE, T3_RATCHET_ACTIVE, TARGET_1_ACHIEVED, TARGET_2_ACHIEVED, TARGET_3_ACHIEVED, STOPPED_IN_PROFIT
    trailing_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    
    # Execution details
    entry_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    exit_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    slippage: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=Decimal("0"))
    commission: Mapped[Decimal] = mapped_column(Numeric(8, 2), default=Decimal("20"))
    stt_tax: Mapped[Decimal] = mapped_column(Numeric(8, 2), default=Decimal("0"))
    
    status: Mapped[str] = mapped_column(String(10), default="PENDING", index=True)  # PENDING, OPEN, CLOSED, CANCELLED
    realized_pnl: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    closed_by: Mapped[str | None] = mapped_column(String(30), nullable=True)      # AUTO_SYSTEM, USER_MANUAL
    exit_reason: Mapped[str | None] = mapped_column(String(60), nullable=True)    # SYSTEM_AUTO_TARGET, SYSTEM_AUTO_STOPLOSS, etc.
    macro_regime: Mapped[str | None] = mapped_column(String(32), nullable=True)
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Relationships
    user: Mapped["User"] = relationship("User", back_populates="paper_trades")

    @property
    def unrealized_pnl(self, current_price: float = 0.0) -> float:
        """Calculate unrealized PnL at a given current price."""
        if self.status != "OPEN" or not self.entry_price:
            return 0.0
        multiplier = 1 if self.direction == "BUY" else -1
        # PnL = (Exit - Entry) * Qty - Commission - STT
        return multiplier * (current_price - float(self.entry_price)) * self.quantity - float(self.commission) - float(self.stt_tax)

    def __repr__(self) -> str:
        return f"<PaperTrade {self.direction} {self.quantity}x{self.symbol} @ {self.entry_price} [{self.status}]>"
