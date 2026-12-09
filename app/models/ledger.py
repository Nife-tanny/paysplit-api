"""The double-entry ledger: PaySplit's single source of truth for money.

Three tables:

- ledger_accounts: "buckets" that hold money. Each user has a salary account
  bucket, each wallet has its own bucket, and PaySplit has a few system buckets
  (money held at the payment provider, payouts on their way to a bank).
- ledger_transactions: one money movement (e.g. "salary received", "₦50,000
  allocated to Rent wallet"). Each has a unique `reference`, so the same
  movement can never be recorded twice.
- ledger_entries: the lines of a transaction. Every transaction has at least
  two lines, and the debit lines always add up to the credit lines
  ("double-entry"). Money is never created or lost: it only moves.

Rules the database itself enforces (see migration 0002):
- transactions and entries are append-only (UPDATE/DELETE raise an error);
- every transaction balances (checked when the database transaction commits);
- amounts are positive whole numbers of kobo (BIGINT, never floats);
- an entry's currency must equal its account's currency.

Balances are never stored. They are calculated by adding up entries.
"""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UUIDPrimaryKey, utcnow


class Side(StrEnum):
    DEBIT = "debit"
    CREDIT = "credit"


class AccountType(StrEnum):
    """What a ledger account represents.

    Accounting reminder: an ASSET is something PaySplit holds (money at the
    provider); a LIABILITY is something PaySplit owes (the users' money).
    Assets grow with debits, liabilities grow with credits.
    """

    # Asset (system): money sitting in PaySplit's balance at the payment provider.
    PROVIDER_CASH = "provider_cash"
    # Expense (system): fees the payment provider kept from incoming payments (stage 5). The user
    # is credited the FULL amount their employer paid; PaySplit absorbs the fee. Grows with debits.
    PROVIDER_FEES = "provider_fees"
    # Liability (system): money taken from a user's balance for a bank transfer that the
    # provider hasn't confirmed yet. "Pending" lives here, so balances stay honest.
    PAYOUTS_IN_TRANSIT = "payouts_in_transit"
    # Liability (per user): unallocated salary we hold for the user (their salary account).
    USER_SALARY = "user_salary"
    # Liability (per wallet): money set aside in one of the user's wallets.
    USER_WALLET = "user_wallet"

    @property
    def normal_side(self) -> Side:
        """The side that INCREASES this account's balance."""
        return Side.DEBIT if self in (AccountType.PROVIDER_CASH, AccountType.PROVIDER_FEES) else Side.CREDIT

    @property
    def is_system(self) -> bool:
        return self in (AccountType.PROVIDER_CASH, AccountType.PROVIDER_FEES, AccountType.PAYOUTS_IN_TRANSIT)


class TransactionKind(StrEnum):
    """Lets history tell movements apart (FR-27: salary receipts, wallet allocations,
    wallet-to-salary moves and beneficiary transfers are distinguishable)."""

    SALARY_RECEIPT = "salary_receipt"  # provider_cash (+ provider_fees) -> user_salary
    WALLET_ALLOCATION = "wallet_allocation"  # user_salary -> user_wallet
    WALLET_TO_SALARY = "wallet_to_salary"  # user_wallet -> user_salary (FR-11)
    BENEFICIARY_TRANSFER = "beneficiary_transfer"  # user_salary -> payouts_in_transit (stage 7)
    TRANSFER_SETTLEMENT = "transfer_settlement"  # payouts_in_transit -> provider_cash (stage 7)
    REVERSAL = "reversal"  # mirror image of an earlier transaction (e.g. a failed transfer)


def _in(values: type[StrEnum]) -> str:
    return ", ".join(f"'{v.value}'" for v in values)


class LedgerAccount(UUIDPrimaryKey, Base):
    __tablename__ = "ledger_accounts"
    __table_args__ = (
        CheckConstraint(f"type IN ({_in(AccountType)})", name="type_valid"),
        CheckConstraint(f"normal_side IN ({_in(Side)})", name="normal_side_valid"),
        CheckConstraint("currency ~ '^[A-Z]{3}$'", name="currency_code"),
        # User accounts belong to a user; system accounts don't. Wallet accounts point at their wallet.
        CheckConstraint("(type IN ('user_salary', 'user_wallet')) = (user_id IS NOT NULL)", name="owner_matches_type"),
        CheckConstraint("(type = 'user_wallet') = (wallet_id IS NOT NULL)", name="wallet_matches_type"),
        # Target of the composite foreign key on ledger_entries (account_id, currency).
        UniqueConstraint("id", "currency", name="uq_ledger_accounts_id_currency"),
        # One salary account per user per currency, one of each system account per currency.
        Index(
            "uq_ledger_accounts_user_salary",
            "user_id",
            "currency",
            unique=True,
            postgresql_where=text("type = 'user_salary'"),
        ),
        Index(
            "uq_ledger_accounts_system",
            "type",
            "currency",
            unique=True,
            postgresql_where=text("user_id IS NULL"),
        ),
    )

    type: Mapped[str] = mapped_column(String(30), nullable=False)
    normal_side: Mapped[str] = mapped_column(String(6), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), index=True)
    wallet_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("wallets.id", ondelete="RESTRICT"), unique=True)
    # Users can never go below zero. Only kept as a switch for future system accounts.
    allow_negative: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # Set when the wallet is deleted; a closed account accepts no new entries.
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, server_default=func.now()
    )


class LedgerTransaction(UUIDPrimaryKey, Base):
    __tablename__ = "ledger_transactions"
    __table_args__ = (
        CheckConstraint(f"kind IN ({_in(TransactionKind)})", name="kind_valid"),
        # A reversal must say what it reverses, and only reversals may.
        CheckConstraint("(kind = 'reversal') = (reverses_transaction_id IS NOT NULL)", name="reversal_link"),
        CheckConstraint("length(reference) > 0", name="reference_not_empty"),
    )

    # The idempotency key of the movement, e.g. "salary:<provider ref>" or "split:<run>:<rule>".
    # UNIQUE: recording the same movement twice is impossible, even under concurrent requests.
    reference: Mapped[str] = mapped_column(String(120), nullable=False, unique=True)
    kind: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    # Whose history this belongs to (None for purely internal system movements).
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), index=True)
    description: Mapped[str] = mapped_column(String(255), nullable=False)
    # UNIQUE: a transaction can be reversed at most once.
    reverses_transaction_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("ledger_transactions.id", ondelete="RESTRICT"), unique=True
    )
    # Links back to the business record (salary payment id, split run id, transfer id...). No PII.
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, server_default=func.now(), index=True
    )


class LedgerEntry(UUIDPrimaryKey, Base):
    __tablename__ = "ledger_entries"
    __table_args__ = (
        CheckConstraint(f"direction IN ({_in(Side)})", name="direction_valid"),
        CheckConstraint("amount_kobo > 0", name="amount_positive"),
        # The entry's currency must be its account's currency: the database refuses
        # to put naira on a dollar account, even if application code tried.
        ForeignKeyConstraint(
            ["account_id", "currency"],
            ["ledger_accounts.id", "ledger_accounts.currency"],
            name="fk_ledger_entries_account_currency",
            ondelete="RESTRICT",
        ),
        # Balance and activity queries read one account's entries, newest first.
        Index("ix_ledger_entries_account_created", "account_id", "created_at"),
    )

    transaction_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ledger_transactions.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    account_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    direction: Mapped[str] = mapped_column(String(6), nullable=False)
    # Whole kobo in a 64-bit integer: up to ~92 quadrillion naira, no rounding ever.
    amount_kobo: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, server_default=func.now()
    )
