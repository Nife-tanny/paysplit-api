"""Shapes for split runs, Run Now and the wallet -> salary move (FR-11, FR-18 to FR-20)."""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StrictBool, StrictInt, model_validator

from app.models.split import AllocationStatus, ExecutionStatus, ExecutionTrigger, SkipReason
from app.models.split_rule import AllocationType, DestinationType
from app.schemas.auth import StrictModel
from app.schemas.common import Money, Pagination
from app.schemas.payouts import TransferSummary
from app.schemas.split_rules import MAX_FIXED_KOBO

STATUS_LABELS = {
    ExecutionStatus.SUCCESSFUL: "Successful",
    ExecutionStatus.PARTIALLY_COMPLETED: "Partially Completed",
    ExecutionStatus.FAILED: "Failed",
    ExecutionStatus.PENDING: "Pending",
}
SKIP_LABELS = {
    SkipReason.INSUFFICIENT_FUNDS: "Skipped — Insufficient Funds",
    SkipReason.AMOUNT_TOO_SMALL: "Skipped — Amount rounds down to ₦0.00",
    SkipReason.TRANSFER_LIMIT: "Skipped — Over your transfer limit",
    SkipReason.DESTINATION_UNAVAILABLE: "Skipped — Destination unavailable (deleted, or name not verified)",
}


class AllocationDestination(BaseModel):
    type: DestinationType
    id: uuid.UUID
    name: str = Field(description="As it was when the split ran (kept even if renamed or deleted later).")


class AllocationMethod(BaseModel):
    type: AllocationType
    fixed_amount: Money | None = None
    percentage_bps: int | None = Field(None, description="Basis points: 2500 = 25%.")
    percentage: str | None = Field(None, examples=["25%"])


class AllocationResponse(BaseModel):
    position: int = Field(description="Evaluation order in this run (1 = first).")
    split_rule_id: uuid.UUID
    priority: int
    destination: AllocationDestination
    allocation: AllocationMethod
    requested: Money = Field(description="What the rule asked for (percentages: of the base amount, rounded down).")
    allocated: Money = Field(description="What was actually moved or set aside (0 when skipped).")
    available_before: Money = Field(description="Funds left when this rule's turn came.")
    status: AllocationStatus
    skip_reason: SkipReason | None
    status_label: str = Field(examples=["Skipped — Insufficient Funds"])
    transfer: "TransferSummary | None" = Field(
        default=None,
        description="Beneficiary allocations only: the latest state of the bank transfer (FR-20). "
        "Full attempt history at GET /v1/payouts/{payout_id}.",
    )


class ExecutionSummary(BaseModel):
    id: uuid.UUID
    trigger: ExecutionTrigger = Field(description="automatic (a confirmed salary) or run_now (you started it).")
    status: ExecutionStatus
    status_label: str = Field(examples=["Partially Completed"])
    salary_payment_id: uuid.UUID | None
    base_amount: Money = Field(description="Percentages are calculated from this: the salary, or the funds used.")
    available: Money = Field(description="Funds the rules were checked against.")
    allocated_to_wallets: Money
    allocated_to_beneficiaries: Money = Field(description="Set aside for transfers (pending until confirmed).")
    remaining: Money = Field(description="Stays in your salary account. Never moved automatically.")
    note: str | None = Field(description="e.g. no_active_rules: nothing to do, the whole amount stays put.")
    created_at: datetime
    completed_at: datetime | None


class ExecutionDetail(ExecutionSummary):
    allocations: list[AllocationResponse]


class ExecutionListResponse(BaseModel):
    data: list[ExecutionSummary]
    pagination: Pagination


class AdminExecutionSummary(ExecutionSummary):
    user_id: uuid.UUID


class AdminExecutionDetail(ExecutionDetail):
    user_id: uuid.UUID


class AdminExecutionListResponse(BaseModel):
    data: list[AdminExecutionSummary]
    pagination: Pagination


class RunNowPreviewResponse(BaseModel):
    can_run: bool
    reason: Literal["no_active_rules", "no_funds_available", "nothing_to_allocate"] | None
    message: str
    preview_token: str = Field(description="Send this back to POST /v1/splits/run-now to confirm exactly this plan.")
    available: Money = Field(
        description="Unallocated salary Run Now may use (excludes money waiting for its own split)."
    )
    allocations: list[AllocationResponse] = Field(description="What WOULD happen. Nothing has moved yet.")
    allocated_to_wallets: Money
    allocated_to_beneficiaries: Money
    remaining: Money
    expected_status: ExecutionStatus
    expected_status_label: str


class RunNowRequest(StrictModel):
    preview_token: str = Field(min_length=32, max_length=32, pattern=r"^[0-9a-f]{32}$")
    confirm: StrictBool = Field(description="Must be true: you reviewed the preview (FR-18).")

    @model_validator(mode="after")
    def _must_confirm(self) -> "RunNowRequest":
        if self.confirm is not True:
            raise ValueError("Set confirm to true to run the split.")
        return self


AmountKobo = Annotated[StrictInt, Field(gt=0, le=MAX_FIXED_KOBO, description="Amount in kobo (₦5,000 = 500000).")]


class WalletMoveRequest(StrictModel):
    amount_kobo: AmountKobo


class WalletMovePreviewResponse(BaseModel):
    action: Literal["Move to Salary Account"] = "Move to Salary Account"
    wallet_id: uuid.UUID
    wallet_name: str
    destination: Literal["salary_account"] = "salary_account"
    amount: Money
    fee: Money = Field(description="Always ₦0.00: an internal move, no bank transfer.")
    wallet_balance_after: Money
    salary_balance_after: Money


class WalletMoveResponse(WalletMovePreviewResponse):
    status: Literal["successful"] = "successful"
    ledger_transaction_id: uuid.UUID
    replayed: bool = Field(description="True when this Idempotency-Key was already used: nothing moved again.")
