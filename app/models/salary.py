"""Salary collection accounts and incoming salary payments (FR-07, FR-32), stage 5.

salary_accounts: the user's dedicated bank account number at the provider (a
Flutterwave static virtual account). One per user. The identity number used to
open it is NOT stored: only which kind it was (BVN or NIN) and where it came from.

salary_payments: one row per incoming payment. Two guards make "the same payment
is never credited twice" a database fact, not just careful code:
- UNIQUE (provider, provider_transaction_id): the provider's id for the payment;
- the ledger transaction reference "salary:<provider>:<transaction id>" (also UNIQUE).
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import BigInteger, Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, Timestamps, UUIDPrimaryKey


class SalaryAccountStatus(StrEnum):
    PENDING = "pending"  # being created at the provider right now
    ACTIVE = "active"  # ready: the user can give the number to their employer
    FAILED = "failed"  # the provider refused or was unreachable; POST again to retry


class IdentitySource(StrEnum):
    DIDIT = "didit"  # the BVN/NIN Didit verified
    SANDBOX_TEST_NUMBER = "sandbox_test_number"  # SANDBOX ONLY: Didit's simulate returned no number


class PaymentSource(StrEnum):
    VIRTUAL_ACCOUNT = "virtual_account"  # the employer paid into the user's salary account
    ADMIN_PAYIN = "admin_payin"  # an admin triggered a test-mode pay-in (FR-32)


class PaymentStatus(StrEnum):
    PENDING = "pending"  # admin pay-in started; the provider hasn't confirmed it yet
    CONFIRMED = "confirmed"  # provider-verified AND recorded in the ledger: the money is the user's
    FAILED = "failed"  # the provider says it failed: nothing was credited


_in = lambda values: ", ".join(f"'{v.value}'" for v in values)  # noqa: E731


class SalaryAccount(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "salary_accounts"
    __table_args__ = (
        CheckConstraint(f"status IN ({_in(SalaryAccountStatus)})", name="status_valid"),
        CheckConstraint(f"identity_source IS NULL OR identity_source IN ({_in(IdentitySource)})", name="source_valid"),
        CheckConstraint("identity_type IS NULL OR identity_type IN ('bvn', 'nin')", name="identity_type_valid"),
        CheckConstraint("status <> 'active' OR account_number IS NOT NULL", name="active_has_number"),
    )

    # UNIQUE: one salary account per user, even if two "create" requests race.
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, unique=True)
    provider: Mapped[str] = mapped_column(String(30), nullable=False)
    status: Mapped[str] = mapped_column(String(10), nullable=False)
    # OUR reference sent to the provider (new one per attempt). Pay-ins into the account carry it back.
    reference: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    provider_account_id: Mapped[str | None] = mapped_column(String(100))
    account_number: Mapped[str | None] = mapped_column(String(20))
    account_name: Mapped[str | None] = mapped_column(String(150))
    bank_name: Mapped[str | None] = mapped_column(String(100))
    identity_type: Mapped[str | None] = mapped_column(String(3))  # bvn or nin: never the number itself
    identity_source: Mapped[str | None] = mapped_column(String(30))
    failure_reason: Mapped[str | None] = mapped_column(String(60))
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SalaryPayment(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "salary_payments"
    __table_args__ = (
        CheckConstraint(f"source IN ({_in(PaymentSource)})", name="source_valid"),
        CheckConstraint(f"status IN ({_in(PaymentStatus)})", name="status_valid"),
        CheckConstraint("amount_kobo > 0", name="amount_positive"),
        CheckConstraint("fee_kobo >= 0 AND fee_kobo < amount_kobo", name="fee_valid"),
        CheckConstraint("currency ~ '^[A-Z]{3}$'", name="currency_code"),
        CheckConstraint(
            "status <> 'confirmed' OR (provider_transaction_id IS NOT NULL AND ledger_transaction_id IS NOT NULL)",
            name="confirmed_is_recorded",
        ),
        CheckConstraint("(source = 'admin_payin') = (admin_id IS NOT NULL)", name="admin_matches_source"),
        # The provider's id for a payment can be recorded once: duplicate webhooks can't double-credit.
        Index(
            "uq_salary_payments_provider_txn",
            "provider",
            "provider_transaction_id",
            unique=True,
            postgresql_where=text("provider_transaction_id IS NOT NULL"),
        ),
        # Idempotency-Key per admin: retrying the same admin request returns the first result.
        Index(
            "uq_salary_payments_admin_idempotency",
            "admin_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
        # An admin pay-in's own reference is unique (virtual-account pay-ins share the account's reference).
        Index(
            "uq_salary_payments_admin_reference",
            "reference",
            unique=True,
            postgresql_where=text("source = 'admin_payin'"),
        ),
        Index("ix_salary_payments_user_created", "user_id", "created_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    salary_account_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("salary_accounts.id", ondelete="RESTRICT"))
    provider: Mapped[str] = mapped_column(String(30), nullable=False)
    source: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(10), nullable=False)
    # The tx_ref: the salary account's reference, or the admin pay-in's own reference (unique).
    reference: Mapped[str | None] = mapped_column(String(100))
    provider_transaction_id: Mapped[str | None] = mapped_column(String(60))
    amount_kobo: Mapped[int] = mapped_column(BigInteger, nullable=False)
    fee_kobo: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="NGN", server_default="NGN")
    provider_status: Mapped[str | None] = mapped_column(String(30))
    ledger_transaction_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("ledger_transactions.id", ondelete="RESTRICT"), unique=True
    )
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # False = recorded in the ledger but NOT split automatically (over the pay-in limit, or the
    # user isn't verified any more). The money stays in the salary account until reviewed.
    split_eligible: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    hold_reason: Mapped[str | None] = mapped_column(String(40))
    admin_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("admins.id", ondelete="RESTRICT"))
    idempotency_key: Mapped[str | None] = mapped_column(String(100))
    request_fingerprint: Mapped[str | None] = mapped_column(String(64))
    confirmed_by: Mapped[str | None] = mapped_column(String(20))  # webhook / admin_confirm / reconcile
