"""Payouts: the bank transfers that pay beneficiaries (FR-28), stage 7.

payouts: ONE row per beneficiary allocation of a split (UNIQUE split_allocation_id), created in
the same database transaction as the split. It is the transfer instruction: who, how much, our
unique reference, and where it stands (pending / retrying / success / failed, Scope Appendix B).
The bank details are COPIED here when the split runs, so the instruction can't change afterwards
(editing a beneficiary later doesn't redirect money that was already set aside).

payout_attempts: every call we made to the provider about a payout, in order (FR-28: "records
retry attempts and their outcomes"):
- action "send": one transfer request. `reference` is what we sent. A new reference is used ONLY
  after the provider has confirmed the previous one failed; after a timeout the SAME reference is
  sent again, and the provider refuses a reference it already has, so nobody is paid twice.
- action "status_check": one "what happened to this reference?" question (reconciliation).

Statuses never move backwards: success and failed are final, and the service refuses to change
a final payout (a contradicting provider answer is flagged for review instead).
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, Timestamps, UUIDPrimaryKey


class PayoutStatus(StrEnum):
    """The Scope's transfer statuses. SUCCESS and FAILED are final."""

    PENDING = "pending"  # first attempt queued, sent, or awaiting the provider's answer
    RETRYING = "retrying"  # an earlier attempt failed; another one is scheduled or in progress
    SUCCESS = "success"  # the provider confirmed the money arrived (settled in the ledger)
    FAILED = "failed"  # gave up after the allowed attempts (money reversed to the salary account)

    @property
    def is_final(self) -> bool:
        return self in (PayoutStatus.SUCCESS, PayoutStatus.FAILED)


class AttemptAction(StrEnum):
    SEND = "send"
    STATUS_CHECK = "status_check"


class AttemptOutcome(StrEnum):
    IN_FLIGHT = "in_flight"  # recorded BEFORE the call, so a crash mid-call is never forgotten
    ACCEPTED = "accepted"  # the provider queued it (pending at the provider)
    SUCCEEDED = "succeeded"
    FAILED = "failed"  # the provider says this reference failed (or refused it): safe to retry with a new one
    NOT_SENT = "not_sent"  # certainly never reached the provider (e.g. proxy missing): safe to resend
    UNCERTAIN = "uncertain"  # sent, but no clear answer (timeout): must be checked before anything else
    NOT_RECEIVED = "not_received"  # the provider has no record of it, well after sending: resend, same reference
    # status_check outcomes
    PENDING = "pending"  # still pending at the provider
    NOT_FOUND = "not_found"  # the provider doesn't know this reference (yet)
    CHECK_FAILED = "check_failed"  # we couldn't ask (outage, proxy missing)


def _in(values: type[StrEnum]) -> str:
    return ", ".join(f"'{v.value}'" for v in values)


class Payout(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "payouts"
    __table_args__ = (
        CheckConstraint(f"status IN ({_in(PayoutStatus)})", name="status_valid"),
        CheckConstraint("amount_kobo > 0", name="amount_positive"),
        CheckConstraint("fee_kobo IS NULL OR fee_kobo >= 0", name="fee_not_negative"),
        CheckConstraint("currency ~ '^[A-Z]{3}$'", name="currency_code"),
        CheckConstraint("account_number ~ '^[0-9]{10}$'", name="account_number_nuban"),
        CheckConstraint("attempt_count >= 0 AND attempt_count <= max_attempts", name="attempts_within_max"),
        # Money follows the status: success <=> settled in the ledger, failed <=> reversed, never both.
        CheckConstraint(
            "(status = 'success') = (settlement_ledger_transaction_id IS NOT NULL)", name="success_is_settled"
        ),
        CheckConstraint(
            "(status = 'failed') = (reversal_ledger_transaction_id IS NOT NULL)", name="failed_is_reversed"
        ),
        CheckConstraint(
            "(status IN ('success', 'failed')) = (completed_at IS NOT NULL AND next_action_at IS NULL)",
            name="final_has_no_next_action",
        ),
        # The worker's "what's due?" query.
        Index("ix_payouts_due", "next_action_at", postgresql_where=text("next_action_at IS NOT NULL")),
        Index("ix_payouts_user_created", "user_id", "created_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    # Traceability (FR-28): payout -> allocation -> execution -> salary payment + split rule.
    split_allocation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("split_allocations.id", ondelete="RESTRICT"), nullable=False, unique=True
    )
    split_execution_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("split_executions.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    beneficiary_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("beneficiaries.id", ondelete="RESTRICT"), nullable=False
    )
    # --- The instruction, copied when the split ran ---
    amount_kobo: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="NGN", server_default="NGN")
    destination_name: Mapped[str] = mapped_column(String(100), nullable=False)  # the user's label, e.g. "Mum"
    bank_code: Mapped[str] = mapped_column(String(10), nullable=False)
    bank_name: Mapped[str] = mapped_column(String(100), nullable=False)
    account_number: Mapped[str] = mapped_column(String(10), nullable=False)  # masked in responses, never logged
    account_name: Mapped[str] = mapped_column(String(150), nullable=False)  # the verified holder name
    narration: Mapped[str] = mapped_column(String(100), nullable=False)
    # Our unique reference for this instruction (= the allocation's payout_reference).
    reference: Mapped[str] = mapped_column(String(60), nullable=False, unique=True)
    # The reference of the latest send (reference, or reference_r2 / _r3 after confirmed failures).
    current_reference: Mapped[str] = mapped_column(String(80), nullable=False, unique=True)
    # --- Where it stands ---
    status: Mapped[str] = mapped_column(String(10), nullable=False)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # sends made
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False)
    status_checks: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # since the last send
    # When the worker should next look at it (send, retry or check). NULL once final.
    next_action_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    provider: Mapped[str | None] = mapped_column(String(30))  # set at the first send
    provider_transfer_id: Mapped[str | None] = mapped_column(String(60))
    fee_kobo: Mapped[int | None] = mapped_column(BigInteger)  # what the provider charged PaySplit
    last_error_code: Mapped[str | None] = mapped_column(String(40))
    failure_reason: Mapped[str | None] = mapped_column(String(200))
    # A provider answer that contradicts a final status (e.g. "successful" after we reversed).
    # Never applied automatically: surfaced to admins for review (Scope: reconciliation).
    needs_review_reason: Mapped[str | None] = mapped_column(String(200))
    settlement_ledger_transaction_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("ledger_transactions.id", ondelete="RESTRICT"), unique=True
    )
    reversal_ledger_transaction_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("ledger_transactions.id", ondelete="RESTRICT"), unique=True
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PayoutAttempt(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "payout_attempts"
    __table_args__ = (
        CheckConstraint(f"action IN ({_in(AttemptAction)})", name="action_valid"),
        CheckConstraint(f"outcome IN ({_in(AttemptOutcome)})", name="outcome_valid"),
        CheckConstraint("(action = 'send') = (attempt_number IS NOT NULL)", name="send_has_number"),
        UniqueConstraint("payout_id", "sequence", name="uq_payout_attempts_payout_sequence"),
        UniqueConstraint("payout_id", "attempt_number", name="uq_payout_attempts_payout_attempt_number"),
        Index("ix_payout_attempts_reference", "reference"),
    )

    payout_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("payouts.id", ondelete="RESTRICT"), nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)  # 1, 2, 3... every call in order
    action: Mapped[str] = mapped_column(String(12), nullable=False)
    attempt_number: Mapped[int | None] = mapped_column(Integer)  # sends only: 1 = first try, 2 = first retry...
    reference: Mapped[str] = mapped_column(String(80), nullable=False)
    outcome: Mapped[str] = mapped_column(String(14), nullable=False)
    provider_status: Mapped[str | None] = mapped_column(String(30))  # the provider's own word
    error_code: Mapped[str | None] = mapped_column(String(40))
    message: Mapped[str | None] = mapped_column(String(200))  # short, never personal data
    source: Mapped[str] = mapped_column(String(12), nullable=False, default="worker")  # worker, webhook, admin
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
