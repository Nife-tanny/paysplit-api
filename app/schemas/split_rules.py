"""Request and response shapes for split rules (FR-14 to FR-17)."""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StrictBool, StrictInt, StringConstraints, model_validator

from app.models.split_rule import (
    FULL_PERCENT_BPS,
    MAX_PRIORITY,
    MIN_PRIORITY,
    AllocationType,
    DestinationType,
    RuleStatus,
)
from app.schemas.auth import StrictModel
from app.schemas.common import Money, Pagination

# ₦100 billion: far above any salary, far below the BIGINT limit.
MAX_FIXED_KOBO = 10_000_000_000_000

RuleName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
FixedKobo = Annotated[
    StrictInt, Field(gt=0, le=MAX_FIXED_KOBO, description="Fixed amount in kobo (₦50,000 = 5000000). Never a float.")
]
PercentageBps = Annotated[
    StrictInt,
    Field(
        ge=1,
        le=FULL_PERCENT_BPS,
        description="Percentage in basis points: 1 bp = 0.01%, so 2500 = 25%, 10000 = 100%. Integers only.",
    ),
]
Priority = Annotated[
    StrictInt, Field(ge=MIN_PRIORITY, le=MAX_PRIORITY, description="1 runs first, 10 last. Ties: older rule first.")
]


def format_bps(bps: int) -> str:
    """2500 -> '25.00%'. Integer arithmetic only."""
    whole, rest = divmod(bps, 100)
    return f"{whole}.{rest:02d}%"


class CreateRuleRequest(StrictModel):
    name: RuleName
    destination_type: DestinationType
    destination_id: uuid.UUID = Field(description="A wallet id or a beneficiary id (matching destination_type).")
    allocation_type: AllocationType
    fixed_amount_kobo: FixedKobo | None = None
    percentage_bps: PercentageBps | None = None
    priority: Priority

    @model_validator(mode="after")
    def _one_allocation_value(self) -> "CreateRuleRequest":
        # Exactly one value, and it must match the method (FR-14: one allocation method per rule).
        if self.allocation_type is AllocationType.FIXED and (
            self.fixed_amount_kobo is None or self.percentage_bps is not None
        ):
            raise ValueError("A fixed rule needs fixed_amount_kobo and no percentage_bps.")
        if self.allocation_type is AllocationType.PERCENTAGE and (
            self.percentage_bps is None or self.fixed_amount_kobo is not None
        ):
            raise ValueError("A percentage rule needs percentage_bps and no fixed_amount_kobo.")
        return self


class UpdateRuleRequest(StrictModel):
    """Send only what changes. The destination can't change: delete the rule and create a new one."""

    name: RuleName | None = None
    allocation_type: AllocationType | None = None
    fixed_amount_kobo: FixedKobo | None = None
    percentage_bps: PercentageBps | None = None
    priority: Priority | None = None


class ConfirmRequest(StrictModel):
    confirm: StrictBool = Field(description="Must be true: you reviewed the rule and want it to run (FR-16).")

    @model_validator(mode="after")
    def _must_confirm(self) -> "ConfirmRequest":
        if self.confirm is not True:
            raise ValueError("Set confirm to true to activate the rule.")
        return self


class RuleDestination(BaseModel):
    type: DestinationType
    id: uuid.UUID
    name: str
    category: str
    status: Literal["active", "deleted"]
    # Beneficiaries only:
    bank_name: str | None = None
    account_number_masked: str | None = None
    account_name: str | None = None
    name_status: str | None = None


class RuleAllocation(BaseModel):
    type: AllocationType
    fixed_amount: Money | None = None
    percentage_bps: int | None = None
    percentage: str | None = Field(None, description="Display only, e.g. 25.00%.")
    description: str = Field(description="Plain-language summary, e.g. '25.00% of each confirmed salary'.")


class RuleBlockerResponse(BaseModel):
    code: str
    message: str


class RuleResponse(BaseModel):
    id: uuid.UUID
    name: str
    status: RuleStatus | Literal["deleted"]
    destination: RuleDestination
    allocation: RuleAllocation
    priority: int
    operational: bool = Field(description="True only if the rule is active and nothing stops it from running.")
    blockers: list[RuleBlockerResponse] = Field(description="Why the rule can't run right now (empty if it can).")
    activated_at: datetime | None
    paused_at: datetime | None
    created_at: datetime
    updated_at: datetime
    deleted_at: datetime | None


class RulesSummaryResponse(BaseModel):
    active_count: int
    active_percentage_bps: int = Field(description="Sum of active percentage rules (max 10000 = 100%).")
    active_percentage: str
    active_fixed_total: Money = Field(description="Sum of active fixed rules, needed from each salary.")


class RuleListResponse(BaseModel):
    data: list[RuleResponse]
    pagination: Pagination
    summary: RulesSummaryResponse
