"""Wallets: a user's purpose-based savings pots (FR-09, FR-10).

A wallet row holds the wallet's DESCRIPTION (name, category, target). It has no
balance column on purpose: the balance is always calculated from the ledger
(see app/models/ledger.py), so there is only one source of truth for money.

Wallets are never removed from the database. "Deleting" a wallet sets
`deleted_at`, which hides it from the normal list but keeps its history.
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, String, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, Timestamps, UUIDPrimaryKey


class WalletCategory(StrEnum):
    """Categories listed in FR-09."""

    SAVINGS = "savings"
    EMERGENCY = "emergency"
    RENT = "rent"
    BILLS = "bills"
    EDUCATION = "education"
    TRAVEL = "travel"
    INVESTMENT = "investment"
    OTHER = "other"


_CATEGORY_SQL = ", ".join(f"'{c.value}'" for c in WalletCategory)


class Wallet(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "wallets"
    __table_args__ = (
        CheckConstraint(f"category IN ({_CATEGORY_SQL})", name="category_valid"),
        # A target is optional, but if set it must be a positive number of kobo (FR-09).
        CheckConstraint("target_amount_kobo IS NULL OR target_amount_kobo > 0", name="target_positive"),
        CheckConstraint("currency ~ '^[A-Z]{3}$'", name="currency_code"),
        # Two ACTIVE wallets of the same user can't share a name ("Rent" and "rent" count as the same).
        # Deleted wallets don't count, so a name can be reused after deleting.
        Index(
            "uq_wallets_user_active_name",
            "user_id",
            func.lower(text("name")),
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    # RESTRICT: a user with wallets can't be hard-deleted, so money history can't vanish.
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(60), nullable=False)
    category: Mapped[str] = mapped_column(String(20), nullable=False)
    description: Mapped[str | None] = mapped_column(String(280))
    # Informational only (FR-10): never locks funds or changes how splits run.
    target_amount_kobo: Mapped[int | None] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="NGN", server_default="NGN")
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    @property
    def is_deleted(self) -> bool:
        return self.deleted_at is not None
