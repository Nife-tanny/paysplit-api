"""Shapes for the admin views (FR-30 to FR-33), stage 10."""

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.common import Money, Pagination
from app.schemas.salary import AdminSalaryPaymentResponse
from app.schemas.splits import AllocationMethod, AllocationResponse, ExecutionSummary


class PlatformStatsResponse(BaseModel):
    total_users: int
    verified_users: int
    unverified_users: int
    users_by_kyc_status: dict[str, int]
    users_with_salary_account: int
    eligible_for_payin: int = Field(description="Verified AND with an active salary account (FR-30).")
    live_salary_confirmed: Money = Field(description="Total confirmed salary paid into salary accounts (real pay-ins).")
    live_salary_payments: int
    test_payins_confirmed: Money = Field(description="Admin sandbox pay-ins, kept apart from live salary (FR-32).")
    test_payins: int
    payments_pending: int
    split_runs_by_status: dict[str, int]
    transfers_by_status: dict[str, int]
    transfers_needing_review: int


class AdminUserSummary(BaseModel):
    id: uuid.UUID
    email: str
    first_name: str
    last_name: str
    email_verified: bool
    kyc_status: str
    kyc_status_label: str
    salary_account_status: str = Field(description="not_created, pending, active or failed")
    eligible_for_payin: bool
    ineligible_reason: str | None = Field(description="not_verified, no_salary_account or account_disabled")
    ineligible_message: str | None
    created_at: datetime


class AdminUserListResponse(BaseModel):
    data: list[AdminUserSummary]
    pagination: Pagination


class AdminRuleResponse(BaseModel):
    id: uuid.UUID
    name: str
    destination_type: str
    allocation: AllocationMethod
    priority: int
    status: str
    deleted: bool


class RuleRunResponse(BaseModel):
    split_execution_id: uuid.UUID
    salary_payment_id: uuid.UUID | None
    trigger: str
    status: str = Field(description="successful, pending, failed or skipped")
    requested: Money
    allocated: Money
    skip_reason: str | None
    transfer_status: str | None
    created_at: datetime


class AdminDestinationResponse(BaseModel):
    kind: str = Field(description="wallet or beneficiary")
    id: uuid.UUID
    name: str
    category: str
    detail: str | None = Field(description="Beneficiaries: bank and MASKED account number.")
    balance: Money | None = Field(description="Wallets only (from the ledger).")
    deleted: bool
    rule: AdminRuleResponse | None = Field(description="The destination's split rule (one per destination).")
    recent_runs: list[RuleRunResponse] = Field(description="Was the rule executed, and what happened (newest first).")


class AdminSalaryAccountView(BaseModel):
    status: str
    bank_name: str | None
    account_number_masked: str | None
    account_name: str | None
    provider: str | None
    identity_type: str | None
    activated_at: datetime | None


class AdminVerificationView(BaseModel):
    provider: str
    state: str
    decline_reason: str | None
    created_at: datetime
    decided_at: datetime | None


class AdminUserDetail(AdminUserSummary):
    country: str | None
    phone_masked: str | None
    expected_salary_day: int | None
    last_login_at: datetime | None
    latest_verification: AdminVerificationView | None
    salary_account: AdminSalaryAccountView | None
    salary_balance: Money
    wallets_total: Money
    in_transit: Money
    salary_payments: list[AdminSalaryPaymentResponse] = Field(description="Newest 20.")
    destinations: list[AdminDestinationResponse]
    split_rules: list[AdminRuleResponse] = Field(description="All rules, including drafts, paused and deleted.")
    split_executions: list[ExecutionSummary] = Field(description="Newest 20 runs.")


class PayinPreviewResponse(BaseModel):
    user_id: uuid.UUID
    eligible: bool
    ineligible_reason: str | None
    ineligible_message: str | None
    salary_account: AdminSalaryAccountView | None
    active_rules: list[AdminRuleResponse] = Field(description="In the order they would run.")
    payin_limit: Money = Field(description="Largest single pay-in allowed for the user's tier.")
    amount: Money | None
    planned_allocations: list[AllocationResponse] = Field(
        description="What the split would do with `amount_kobo` (same planner as the real split). Nothing moves."
    )
    planned_remaining: Money | None = Field(description="What would stay in the salary account.")


class AdminSalaryTransaction(AdminSalaryPaymentResponse):
    user_email: str
    test_payin: bool = Field(description="True = an admin sandbox pay-in, never a live salary (FR-32).")
    split_status: str | None = Field(description="The automatic split's status, or null if none yet.")


class AdminSalaryTransactionList(BaseModel):
    data: list[AdminSalaryTransaction]
    pagination: Pagination


class AdminSalaryTransactionDetail(AdminSalaryTransaction):
    started_by_admin: str | None = Field(description="Admin pay-ins: the admin's email.")
    split: ExecutionSummary | None
    allocations: list[AllocationResponse]


class UpdateAdminProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    first_name: str | None = Field(default=None, min_length=1, max_length=100)
    last_name: str | None = Field(default=None, min_length=1, max_length=100)
    phone: str | None = Field(
        default=None, max_length=20, description="Nigerian mobile number; empty string removes it."
    )
