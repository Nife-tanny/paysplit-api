"""Request and response shapes for wallets (FR-09, FR-10)."""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StrictInt, StringConstraints

from app.models.wallet import WalletCategory
from app.schemas.auth import StrictModel
from app.schemas.common import Money, Pagination

# ₦100 billion. Far above any real target, far below the BIGINT limit, and stops silly values.
MAX_TARGET_KOBO = 10_000_000_000_000

WalletName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
WalletDescription = Annotated[str, StringConstraints(strip_whitespace=True, max_length=280)]
# StrictInt: 150000 is accepted; 1500.50, "150000" and true are rejected. Money is never a float.
TargetKobo = Annotated[
    StrictInt,
    Field(
        gt=0,
        le=MAX_TARGET_KOBO,
        description="Optional savings target in kobo (₦1,500 = 150000). Informational only: never locks funds.",
    ),
]


class CreateWalletRequest(StrictModel):
    name: WalletName
    category: WalletCategory
    target_amount_kobo: TargetKobo | None = None
    description: WalletDescription | None = None


class UpdateWalletRequest(StrictModel):
    """Send only the fields to change. Send `"target_amount_kobo": null` to remove the target."""

    name: WalletName | None = None
    category: WalletCategory | None = None
    target_amount_kobo: TargetKobo | None = None
    description: WalletDescription | None = None


class TargetProgress(BaseModel):
    target: Money
    progress_percent: int = Field(description="Balance as a whole percentage of the target, rounded down, max 100.")
    reached: bool
    remaining: Money = Field(description="How much more is needed to reach the target (0 once reached).")


class WalletSummary(BaseModel):
    id: uuid.UUID
    name: str
    category: WalletCategory
    description: str | None
    currency: str
    balance: Money = Field(description="Available balance, calculated from the ledger.")
    target: TargetProgress | None = Field(description="Null when no target is set.")
    status: Literal["active", "deleted"]
    created_at: datetime
    updated_at: datetime
    deleted_at: datetime | None


class WalletDetail(WalletSummary):
    total_allocated: Money = Field(description="Everything ever allocated to this wallet, minus reversals.")
    total_moved_to_salary: Money = Field(description="Everything moved back to the salary account (FR-11).")
    pending: Money = Field(
        description="Money on its way in or out and not available yet. Always 0 today: wallet movements are instant."
    )
    split_rule_id: uuid.UUID | None = Field(
        None, description="The wallet's split rule, if any (one per wallet). Split rules arrive in stage 4."
    )


class WalletListResponse(BaseModel):
    data: list[WalletSummary]
    pagination: Pagination


class WalletActivityItem(BaseModel):
    entry_id: uuid.UUID
    transaction_id: uuid.UUID
    reference: str
    kind: str = Field(description="salary_receipt, wallet_allocation, wallet_to_salary, reversal, ...")
    direction: Literal["in", "out"]
    amount: Money
    description: str
    reverses_transaction_id: uuid.UUID | None
    created_at: datetime


class WalletActivityResponse(BaseModel):
    data: list[WalletActivityItem]
    pagination: Pagination


class CategoryResponse(BaseModel):
    data: list[WalletCategory]
