"""Split executions and their allocations (FR-18 to FR-20), stage 6.

split_executions: one row per run of the user's rules.
- trigger "automatic": started by ONE confirmed salary payment. UNIQUE (salary_payment_id)
  makes "the same salary payment is never split twice" a database fact.
- trigger "run_now": started by the user (FR-18 Run Now). Recorded separately, never linked
  to a salary payment, and protected by UNIQUE (user_id, idempotency_key).

split_allocations: one row per rule evaluated in a run. The rule and its destination are
COPIED into the row (name, allocation method, value, priority), so history still reads
correctly after a rule or destination is edited or deleted (FR-20).
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, Timestamps, UUIDPrimaryKey


class ExecutionTrigger(StrEnum):
    AUTOMATIC = "automatic"  # a confirmed salary payment arrived
    RUN_NOW = "run_now"  # the user pressed Run Now


class ExecutionStatus(StrEnum):
    """FR-19's four outcomes."""

    SUCCESSFUL = "successful"  # every applicable allocation succeeded
    PARTIALLY_COMPLETED = "partially_completed"  # at least one succeeded, another was skipped or failed
    FAILED = "failed"  # nothing succeeded
    PENDING = "pending"  # some allocations still wait for confirmation (beneficiary payouts, stage 7)


class AllocationStatus(StrEnum):
    SUCCESSFUL = "successful"  # money is in the wallet (or, from stage 7, the transfer was confirmed)
    PENDING = "pending"  # set aside for a beneficiary transfer that hasn't been confirmed yet
    FAILED = "failed"  # the transfer failed and the money went back to the salary account (stage 7)
    SKIPPED = "skipped"  # not executed at all; see skip_reason


class SkipReason(StrEnum):
    INSUFFICIENT_FUNDS = "insufficient_funds"  # FR-19 "Skipped — Insufficient Funds"
    AMOUNT_TOO_SMALL = "amount_too_small"  # a percentage that rounds down to 0 kobo
    TRANSFER_LIMIT = "transfer_limit"  # the beneficiary transfer would break the user's tier limits
    DESTINATION_UNAVAILABLE = "destination_unavailable"  # wallet/beneficiary deleted, or name not verified


_in = lambda values: ", ".join(f"'{v.value}'" for v in values)  # noqa: E731


class SplitExecution(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "split_executions"
    __table_args__ = (
        CheckConstraint(f"trigger IN ({_in(ExecutionTrigger)})", name="trigger_valid"),
        CheckConstraint(f"status IN ({_in(ExecutionStatus)})", name="status_valid"),
        CheckConstraint("currency ~ '^[A-Z]{3}$'", name="currency_code"),
        # Automatic runs belong to exactly one salary payment; Run Now runs to none, and carry an Idempotency-Key.
        CheckConstraint("(trigger = 'automatic') = (salary_payment_id IS NOT NULL)", name="payment_matches_trigger"),
        CheckConstraint("trigger <> 'run_now' OR idempotency_key IS NOT NULL", name="run_now_has_key"),
        CheckConstraint(
            "base_amount_kobo >= 0 AND available_kobo >= 0 AND allocated_to_wallets_kobo >= 0 "
            "AND allocated_to_beneficiaries_kobo >= 0",
            name="amounts_not_negative",
        ),
        # Allocations can never exceed the funds the run started with (FR-19).
        CheckConstraint(
            "allocated_to_wallets_kobo + allocated_to_beneficiaries_kobo <= available_kobo",
            name="allocations_within_available",
        ),
        Index(
            "uq_split_executions_user_idempotency",
            "user_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
        Index("ix_split_executions_user_created", "user_id", "created_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    trigger: Mapped[str] = mapped_column(String(10), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    # UNIQUE: one automatic split per salary payment, even if two webhooks race (FR-07, FR-18).
    salary_payment_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("salary_payments.id", ondelete="RESTRICT"), unique=True
    )
    # What percentages are calculated from: the confirmed salary (automatic) or the funds used (Run Now).
    base_amount_kobo: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # Funds the rules were checked against at the start of the run.
    available_kobo: Mapped[int] = mapped_column(BigInteger, nullable=False)
    allocated_to_wallets_kobo: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    # Set aside for beneficiaries (pending until stage 7 confirms the transfer; returned if it fails).
    allocated_to_beneficiaries_kobo: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="NGN", server_default="NGN")
    # Why a run had nothing to do or couldn't run (e.g. no_active_rules, kyc_required).
    note: Mapped[str | None] = mapped_column(String(60))
    idempotency_key: Mapped[str | None] = mapped_column(String(100))
    request_fingerprint: Mapped[str | None] = mapped_column(String(64))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    @property
    def remaining_kobo(self) -> int:
        """Left in the salary account from this run's funds (FR-19: never moved automatically)."""
        return self.available_kobo - self.allocated_to_wallets_kobo - self.allocated_to_beneficiaries_kobo


class SplitAllocation(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "split_allocations"
    __table_args__ = (
        CheckConstraint(f"status IN ({_in(AllocationStatus)})", name="status_valid"),
        CheckConstraint(f"skip_reason IS NULL OR skip_reason IN ({_in(SkipReason)})", name="skip_reason_valid"),
        CheckConstraint("destination_type IN ('wallet', 'beneficiary')", name="destination_type_valid"),
        CheckConstraint("allocation_type IN ('fixed', 'percentage')", name="allocation_type_valid"),
        CheckConstraint("requested_kobo >= 0 AND allocated_kobo >= 0", name="amounts_not_negative"),
        # Never partial (FR-19): executed = the full requested amount; skipped = nothing, with a reason.
        CheckConstraint(
            "(status = 'skipped') = (skip_reason IS NOT NULL)",
            name="skip_has_reason",
        ),
        CheckConstraint(
            "(status IN ('skipped', 'failed') AND allocated_kobo = 0) "
            "OR (status IN ('successful', 'pending') AND allocated_kobo = requested_kobo "
            "AND ledger_transaction_id IS NOT NULL)",
            name="executed_in_full",
        ),
        UniqueConstraint("execution_id", "split_rule_id", name="uq_split_allocations_execution_rule"),
        UniqueConstraint("execution_id", "position", name="uq_split_allocations_execution_position"),
    )

    execution_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("split_executions.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    split_rule_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("split_rules.id", ondelete="RESTRICT"), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)  # 1 = evaluated first
    # --- Snapshot of the rule and destination at run time (FR-20 history) ---
    destination_type: Mapped[str] = mapped_column(String(12), nullable=False)
    wallet_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("wallets.id", ondelete="RESTRICT"))
    beneficiary_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("beneficiaries.id", ondelete="RESTRICT"))
    destination_name: Mapped[str] = mapped_column(String(100), nullable=False)
    allocation_type: Mapped[str] = mapped_column(String(10), nullable=False)
    fixed_amount_kobo: Mapped[int | None] = mapped_column(BigInteger)
    percentage_bps: Mapped[int | None] = mapped_column(Integer)
    priority: Mapped[int] = mapped_column(Integer, nullable=False)
    # --- Outcome ---
    requested_kobo: Mapped[int] = mapped_column(BigInteger, nullable=False)
    allocated_kobo: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    available_before_kobo: Mapped[int] = mapped_column(BigInteger, nullable=False)  # FR-19: shown on a skip
    status: Mapped[str] = mapped_column(String(12), nullable=False)
    skip_reason: Mapped[str | None] = mapped_column(String(30))
    ledger_transaction_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("ledger_transactions.id", ondelete="RESTRICT"), unique=True
    )
    # Our unique reference for the beneficiary transfer (stage 7 sends it to the provider).
    payout_reference: Mapped[str | None] = mapped_column(String(60), unique=True)
