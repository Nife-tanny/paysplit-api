"""Request and response shapes for banks and beneficiaries (FR-12, FR-13)."""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints

from app.models.beneficiary import BeneficiaryCategory, NameStatus
from app.models.split_rule import RuleStatus
from app.schemas.auth import StrictModel
from app.schemas.common import Pagination

BeneficiaryName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
Narration = Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)]
# NUBAN: every Nigerian bank account number is exactly 10 digits.
AccountNumber = Annotated[
    str, StringConstraints(strip_whitespace=True, pattern=r"^[0-9]{10}$"), Field(description="10-digit NUBAN.")
]
BankCode = Annotated[
    str,
    StringConstraints(strip_whitespace=True, pattern=r"^[0-9A-Za-z]{3,10}$"),
    Field(description="Code from GET /v1/banks, e.g. 044 for Access Bank."),
]


def mask_account_number(account_number: str) -> str:
    """0690000031 -> ******0031. Full numbers are never returned by the API (FR-12, FR-13)."""
    return "*" * (len(account_number) - 4) + account_number[-4:]


class BankResponse(BaseModel):
    code: str
    name: str


class BankListResponse(BaseModel):
    data: list[BankResponse]
    source: Literal["provider", "fallback"] = Field(
        description="`fallback` = the provider's list was unavailable, a built-in list of major banks is shown."
    )


class ResolveAccountRequest(StrictModel):
    bank_code: BankCode
    account_number: AccountNumber


class ResolveAccountResponse(BaseModel):
    bank_code: str
    bank_name: str
    account_number_masked: str
    name_status: NameStatus
    account_name: str | None = Field(description="The name the bank holds. Null when it couldn't be verified now.")
    message: str


class CreateBeneficiaryRequest(StrictModel):
    name: BeneficiaryName = Field(description="Your label for this person or account, e.g. 'Mum'.")
    category: BeneficiaryCategory
    bank_code: BankCode
    account_number: AccountNumber
    narration: Narration | None = Field(None, description="Optional payment narration / reference.")


class UpdateBeneficiaryRequest(StrictModel):
    """Send only the fields to change. Changing bank_code or account_number re-checks the account name."""

    name: BeneficiaryName | None = None
    category: BeneficiaryCategory | None = None
    narration: Narration | None = None
    bank_code: BankCode | None = None
    account_number: AccountNumber | None = None


class LinkedRule(BaseModel):
    id: uuid.UUID
    name: str
    status: RuleStatus


class BeneficiaryResponse(BaseModel):
    id: uuid.UUID
    name: str
    category: BeneficiaryCategory
    bank_code: str
    bank_name: str
    account_number_masked: str = Field(description="Only the last 4 digits are shown.")
    account_name: str | None = Field(description="The account holder's name from the lookup (null if unverified).")
    name_status: NameStatus = Field(
        description="`unverified`: no provider could confirm the name yet. Rules paying it can't be activated."
    )
    name_verified_at: datetime | None
    narration: str | None
    currency: str
    status: Literal["active", "deleted"]
    split_rule: LinkedRule | None = Field(description="The beneficiary's split rule, if any (one per beneficiary).")
    created_at: datetime
    updated_at: datetime
    deleted_at: datetime | None


class BeneficiaryListResponse(BaseModel):
    data: list[BeneficiaryResponse]
    pagination: Pagination


class BeneficiaryCategoryResponse(BaseModel):
    data: list[BeneficiaryCategory]
