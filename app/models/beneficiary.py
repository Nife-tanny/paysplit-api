"""Beneficiaries: external bank accounts a user pays through split rules (FR-12, FR-13).

Like wallets, beneficiaries are never removed from the database: "deleting" sets
`deleted_at`, so old transfers keep pointing at a real row.

The account holder's name is checked with a lookup provider before money can go
there. If no provider could answer when the beneficiary was saved, it is stored
as "unverified" (Nife's rule: don't block the user), and a rule that pays it
can't be activated until the name is verified.
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, Timestamps, UUIDPrimaryKey


class BeneficiaryCategory(StrEnum):
    """Categories listed in FR-12."""

    FAMILY = "family"
    PERSONAL = "personal"
    RENT = "rent"
    UTILITIES = "utilities"
    EDUCATION = "education"
    BILLS = "bills"
    OTHER = "other"


class NameStatus(StrEnum):
    VERIFIED = "verified"  # a provider returned the account holder's name
    UNVERIFIED = "unverified"  # no provider could answer yet; retry with POST /verify-name


_CATEGORY_SQL = ", ".join(f"'{c.value}'" for c in BeneficiaryCategory)
_NAME_STATUS_SQL = ", ".join(f"'{s.value}'" for s in NameStatus)


class Beneficiary(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "beneficiaries"
    __table_args__ = (
        CheckConstraint(f"category IN ({_CATEGORY_SQL})", name="category_valid"),
        CheckConstraint(f"name_status IN ({_NAME_STATUS_SQL})", name="name_status_valid"),
        # Nigerian bank accounts (NUBAN) are exactly 10 digits.
        CheckConstraint("account_number ~ '^[0-9]{10}$'", name="account_number_nuban"),
        # A verified beneficiary always has the name that was verified.
        CheckConstraint("name_status <> 'verified' OR account_name IS NOT NULL", name="verified_has_name"),
        CheckConstraint("currency ~ '^[A-Z]{3}$'", name="currency_code"),
        # The same bank account can't be saved twice by one user (deleted ones don't count).
        # Otherwise "one split rule per beneficiary" could be dodged with a duplicate.
        Index(
            "uq_beneficiaries_user_active_account",
            "user_id",
            "bank_code",
            "account_number",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True)
    # The user's own label, e.g. "Mum" (FR-12 "Beneficiary name").
    name: Mapped[str] = mapped_column(String(60), nullable=False)
    category: Mapped[str] = mapped_column(String(20), nullable=False)
    bank_code: Mapped[str] = mapped_column(String(10), nullable=False)
    bank_name: Mapped[str] = mapped_column(String(100), nullable=False)
    # Stored in full because payouts need it; masked in every API response and never logged.
    account_number: Mapped[str] = mapped_column(String(10), nullable=False)
    # The name the bank holds for this account (from the lookup). Null while unverified.
    account_name: Mapped[str | None] = mapped_column(String(150))
    name_status: Mapped[str] = mapped_column(String(12), nullable=False)
    name_provider: Mapped[str | None] = mapped_column(String(30))
    name_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    narration: Mapped[str | None] = mapped_column(String(100))
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="NGN", server_default="NGN")
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    @property
    def is_deleted(self) -> bool:
        return self.deleted_at is not None

    @property
    def is_name_verified(self) -> bool:
        return self.name_status == NameStatus.VERIFIED.value


class ResolvedAccountName(UUIDPrimaryKey, Base):
    """Cache of successful account-name lookups: one row per bank account (Nife's rule).

    Why: lookups cost money on live accounts and are rate-limited in test mode
    (Paystack: 3 a day on real banks). Once a provider has told us whose account
    this is, nobody (no user, no retry) asks a provider again for the same account.
    Only SUCCESSFUL answers are stored: an outage is not remembered as "invalid".
    """

    __tablename__ = "resolved_account_names"
    __table_args__ = (
        Index("uq_resolved_account_names_bank_account", "bank_code", "account_number", unique=True),
        CheckConstraint("account_number ~ '^[0-9]{10}$'", name="account_number_nuban"),
    )

    bank_code: Mapped[str] = mapped_column(String(10), nullable=False)
    account_number: Mapped[str] = mapped_column(String(10), nullable=False)
    account_name: Mapped[str] = mapped_column(String(150), nullable=False)
    provider: Mapped[str] = mapped_column(String(30), nullable=False)
    resolved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))
