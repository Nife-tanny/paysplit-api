"""Shapes for the salary account and salary payments (FR-07, FR-32)."""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StrictInt

from app.models.salary import PaymentSource, PaymentStatus
from app.schemas.auth import StrictModel
from app.schemas.common import Money, Pagination
from app.schemas.split_rules import MAX_FIXED_KOBO


class SalaryAccountResponse(BaseModel):
    status: Literal["not_created", "pending", "active", "failed"]
    account_number: str | None = Field(description="Give this to your employer. Shown in full: it's YOUR account.")
    account_name: str | None
    bank_name: str | None
    provider: str | None
    identity_type: Literal["bvn", "nin"] | None = Field(
        description="Which number opened the account (never the number)."
    )
    sandbox_identity: bool = Field(
        description="True only in sandbox: a test NIN was used because the sandbox verification returned no number."
    )
    failure_reason: str | None
    next_step: str | None
    created_at: datetime | None
    activated_at: datetime | None


class SalaryPaymentResponse(BaseModel):
    id: uuid.UUID
    source: PaymentSource
    status: PaymentStatus
    amount: Money = Field(description="What was paid. The user is credited the full amount.")
    provider_fee: Money = Field(description="Kept by the provider; absorbed by PaySplit, not the user.")
    provider: str
    split_eligible: bool = Field(description="False = held in the salary account (see hold_reason), not auto-split.")
    hold_reason: str | None
    confirmed_at: datetime | None
    created_at: datetime


class AdminSalaryPaymentResponse(SalaryPaymentResponse):
    user_id: uuid.UUID
    reference: str | None
    provider_transaction_id: str | None
    provider_status: str | None
    confirmed_by: str | None
    outcome: str | None = Field(None, description="What the last check did (credited, duplicate, still_pending...).")


class SalaryPaymentListResponse(BaseModel):
    data: list[SalaryPaymentResponse]
    pagination: Pagination


class AdminSalaryPaymentListResponse(BaseModel):
    data: list[AdminSalaryPaymentResponse]
    pagination: Pagination


class AdminPayinRequest(StrictModel):
    user_id: uuid.UUID
    amount_kobo: Annotated[
        StrictInt, Field(gt=0, le=MAX_FIXED_KOBO, description="Salary amount in kobo (₦250,000 = 25000000).")
    ]
