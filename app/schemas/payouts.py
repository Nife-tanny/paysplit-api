"""Shapes for beneficiary payouts (bank transfers) and their attempts (FR-20, FR-23, FR-28), stage 7."""

import uuid
from datetime import datetime

from pydantic import BaseModel, Field

from app.models.payout import AttemptAction, AttemptOutcome, Payout, PayoutAttempt, PayoutStatus
from app.schemas.beneficiaries import mask_account_number
from app.schemas.common import Money, Pagination

# FR-23: "An uncertain provider response is not presented as a definitive failure."
STATUS_LABELS = {
    PayoutStatus.PENDING: "Pending — waiting for the bank transfer to be confirmed",
    PayoutStatus.RETRYING: "Retrying — an attempt failed, another one is scheduled",
    PayoutStatus.SUCCESS: "Successful",
    PayoutStatus.FAILED: "Failed — money returned to your salary account",
}


class TransferSummary(BaseModel):
    """The latest state of a beneficiary allocation's transfer (shown inside a split's breakdown)."""

    payout_id: uuid.UUID
    status: PayoutStatus
    status_label: str
    attempts: int = Field(description="Transfer requests sent so far.")
    max_attempts: int
    next_action_at: datetime | None = Field(description="When PaySplit will next send, retry or check it.")
    last_error_code: str | None

    @classmethod
    def of(cls, payout: Payout) -> "TransferSummary":
        status = PayoutStatus(payout.status)
        return cls(
            payout_id=payout.id,
            status=status,
            status_label=STATUS_LABELS[status],
            attempts=payout.attempt_count,
            max_attempts=payout.max_attempts,
            next_action_at=payout.next_action_at,
            last_error_code=payout.last_error_code,
        )


class PayoutDestination(BaseModel):
    beneficiary_id: uuid.UUID
    name: str = Field(description="Your label for the beneficiary, as it was when the split ran.")
    bank_code: str
    bank_name: str
    account_number_masked: str = Field(examples=["******0031"])
    account_name: str = Field(description="The holder name the bank returned when the beneficiary was verified.")


class PayoutSummary(BaseModel):
    id: uuid.UUID
    status: PayoutStatus = Field(description="pending / retrying / success / failed. success and failed are final.")
    status_label: str
    amount: Money
    fee: Money | None = Field(description="Charged by the provider to PaySplit (never to you). Known once successful.")
    destination: PayoutDestination
    reference: str = Field(description="PaySplit's unique reference for this transfer instruction.")
    current_reference: str = Field(description="Reference of the latest attempt (…_r2, …_r3 after confirmed failures).")
    attempts: int
    max_attempts: int
    next_action_at: datetime | None
    last_error_code: str | None = Field(
        description="e.g. transfer_failed, proxy_not_configured, ip_not_whitelisted, provider_no_answer."
    )
    failure_reason: str | None
    split_execution_id: uuid.UUID
    split_allocation_id: uuid.UUID
    provider: str | None
    provider_transfer_id: str | None = Field(description="The provider's id for the transfer, when known (FR-23).")
    created_at: datetime
    completed_at: datetime | None

    @classmethod
    def fields_of(cls, p: Payout) -> dict:
        status = PayoutStatus(p.status)
        return {
            "id": p.id,
            "status": status,
            "status_label": STATUS_LABELS[status],
            "amount": Money.of(p.amount_kobo, p.currency),
            "fee": Money.of(p.fee_kobo, p.currency) if p.fee_kobo is not None else None,
            "destination": PayoutDestination(
                beneficiary_id=p.beneficiary_id,
                name=p.destination_name,
                bank_code=p.bank_code,
                bank_name=p.bank_name,
                account_number_masked=mask_account_number(p.account_number),
                account_name=p.account_name,
            ),
            "reference": p.reference,
            "current_reference": p.current_reference,
            "attempts": p.attempt_count,
            "max_attempts": p.max_attempts,
            "next_action_at": p.next_action_at,
            "last_error_code": p.last_error_code,
            "failure_reason": p.failure_reason,
            "split_execution_id": p.split_execution_id,
            "split_allocation_id": p.split_allocation_id,
            "provider": p.provider,
            "provider_transfer_id": p.provider_transfer_id,
            "created_at": p.created_at,
            "completed_at": p.completed_at,
        }


class AttemptResponse(BaseModel):
    sequence: int = Field(description="Order of every call made about this transfer.")
    action: AttemptAction = Field(description="send = a transfer request; status_check = asking the provider.")
    attempt_number: int | None = Field(description="Sends only: 1 = first try, 2 = first retry, ...")
    reference: str
    outcome: AttemptOutcome
    provider_status: str | None
    error_code: str | None
    message: str | None
    source: str = Field(description="worker, webhook or admin.")
    created_at: datetime
    finished_at: datetime | None

    @classmethod
    def of(cls, a: PayoutAttempt) -> "AttemptResponse":
        return cls(
            sequence=a.sequence,
            action=AttemptAction(a.action),
            attempt_number=a.attempt_number,
            reference=a.reference,
            outcome=AttemptOutcome(a.outcome),
            provider_status=a.provider_status,
            error_code=a.error_code,
            message=a.message,
            source=a.source,
            created_at=a.created_at,
            finished_at=a.finished_at,
        )


class PayoutDetail(PayoutSummary):
    attempts_log: list[AttemptResponse] = Field(description="Every send and status check, oldest first (FR-28).")


class PayoutListResponse(BaseModel):
    data: list[PayoutSummary]
    pagination: Pagination


class AdminPayoutSummary(PayoutSummary):
    user_id: uuid.UUID
    needs_review_reason: str | None = Field(
        description="Set when the provider's answer contradicts a final status. Never applied automatically."
    )


class AdminPayoutDetail(AdminPayoutSummary):
    attempts_log: list[AttemptResponse]


class AdminPayoutListResponse(BaseModel):
    data: list[AdminPayoutSummary]
    pagination: Pagination


class WorkerRunResponse(BaseModel):
    claimed: int = Field(description="Payouts that were due and handled in this run.")
    outcomes: dict[str, int] = Field(
        description="How many ended each way: succeeded, pending, retry_scheduled, failed, uncertain, check_failed..."
    )


class TransferSetupResponse(BaseModel):
    """Non-secret facts about how transfers are sent. Never shows keys or the proxy URL."""

    country: str
    setup: dict[str, str | bool] = Field(
        description=(
            "provider, payout_api (v3 or v4), test_mode / v4_sandbox, transfer_route (fixie_proxy, direct or "
            "refused_no_proxy), test_transfer_mock, and whether the keys and webhook secret are configured."
        )
    )
