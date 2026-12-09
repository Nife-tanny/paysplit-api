"""Split rules: "send this much of my salary to that wallet or beneficiary" (FR-14 to FR-17).

One row = one destination + one allocation method + a priority.

Money rules stored here (the engine in stage 6 applies them):
- fixed rules store a whole number of kobo; percentage rules store BASIS POINTS
  (1 bp = 0.01%, so 2500 = 25%). Both are integers: no floats anywhere.
- percentages are taken from the ORIGINAL confirmed salary, rounded down to the kobo.
- priority 1 runs first, 10 last; equal priorities run oldest rule first.

Rules are never removed: "deleting" sets `deleted_at`, so split history can still
show which rule produced each allocation.
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, Integer, SmallInteger, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, Timestamps, UUIDPrimaryKey


class DestinationType(StrEnum):
    WALLET = "wallet"
    BENEFICIARY = "beneficiary"


class AllocationType(StrEnum):
    FIXED = "fixed"
    PERCENTAGE = "percentage"


class RuleStatus(StrEnum):
    DRAFT = "draft"  # saved, never runs
    ACTIVE = "active"  # runs when a confirmed salary arrives (stage 6)
    PAUSED = "paused"  # was active; skipped until resumed


MIN_PRIORITY, MAX_PRIORITY = 1, 10
FULL_PERCENT_BPS = 10_000  # 100.00%

_in = lambda values: ", ".join(f"'{v.value}'" for v in values)  # noqa: E731


class SplitRule(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "split_rules"
    __table_args__ = (
        CheckConstraint(f"destination_type IN ({_in(DestinationType)})", name="destination_type_valid"),
        CheckConstraint(f"allocation_type IN ({_in(AllocationType)})", name="allocation_type_valid"),
        CheckConstraint(f"status IN ({_in(RuleStatus)})", name="status_valid"),
        CheckConstraint(f"priority BETWEEN {MIN_PRIORITY} AND {MAX_PRIORITY}", name="priority_range"),
        # Exactly one destination, and it matches destination_type.
        CheckConstraint(
            "(destination_type = 'wallet' AND wallet_id IS NOT NULL AND beneficiary_id IS NULL) OR "
            "(destination_type = 'beneficiary' AND beneficiary_id IS NOT NULL AND wallet_id IS NULL)",
            name="one_destination",
        ),
        # Exactly one allocation value, and it matches allocation_type.
        CheckConstraint(
            "(allocation_type = 'fixed' AND fixed_amount_kobo > 0 AND percentage_bps IS NULL) OR "
            f"(allocation_type = 'percentage' AND percentage_bps BETWEEN 1 AND {FULL_PERCENT_BPS} "
            "AND fixed_amount_kobo IS NULL)",
            name="one_allocation",
        ),
        CheckConstraint("currency ~ '^[A-Z]{3}$'", name="currency_code"),
        # FR-14: at most ONE (not deleted) rule per wallet and per beneficiary. The database
        # enforces it, so two simultaneous "create rule" requests can't both succeed.
        Index("uq_split_rules_wallet", "wallet_id", unique=True, postgresql_where=text("deleted_at IS NULL")),
        Index("uq_split_rules_beneficiary", "beneficiary_id", unique=True, postgresql_where=text("deleted_at IS NULL")),
        # The engine reads "this user's active rules in priority order" on every salary.
        Index("ix_split_rules_user_order", "user_id", "priority", "created_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    name: Mapped[str] = mapped_column(String(60), nullable=False)
    destination_type: Mapped[str] = mapped_column(String(12), nullable=False)
    wallet_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("wallets.id", ondelete="RESTRICT"))
    beneficiary_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("beneficiaries.id", ondelete="RESTRICT"))
    allocation_type: Mapped[str] = mapped_column(String(12), nullable=False)
    fixed_amount_kobo: Mapped[int | None] = mapped_column(BigInteger)
    percentage_bps: Mapped[int | None] = mapped_column(Integer)
    priority: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    status: Mapped[str] = mapped_column(String(10), nullable=False, default=RuleStatus.DRAFT.value)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="NGN", server_default="NGN")
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    @property
    def is_deleted(self) -> bool:
        return self.deleted_at is not None

    @property
    def destination_id(self) -> uuid.UUID:
        destination = self.wallet_id if self.destination_type == DestinationType.WALLET.value else self.beneficiary_id
        assert destination is not None  # noqa: S101 - guaranteed by the one_destination constraint
        return destination
