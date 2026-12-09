"""Request and response shapes for /v1/me, the profile and eligibility."""

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.models.kyc import KycStatus
from app.schemas.common import Money


class CountryResponse(BaseModel):
    code: str = Field(description="ISO 3166-1 alpha-2 code.", examples=["NG"])
    name: str = Field(examples=["Nigeria"])
    calling_code: str = Field(examples=["+234"])
    id_types: list[str] = Field(description="Identifiers accepted for verification (one is enough).")


class UpdateProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    country: str = Field(min_length=2, max_length=2, description="ISO 3166-1 alpha-2 code. Only NG today.")
    phone: str = Field(
        min_length=5,
        max_length=20,
        description="Mobile number, local or international format (e.g. 08031234567 or +2348031234567). "
        "Validated for the selected country and stored in E.164.",
    )


class ProfileResponse(BaseModel):
    country: str | None
    phone: str | None = Field(description="E.164 format, e.g. +2348031234567.")
    completed: bool
    completed_at: datetime | None


class OnboardingStep(BaseModel):
    step: str = Field(description="email_verification, profile or identity_verification")
    done: bool


class OnboardingResponse(BaseModel):
    steps: list[OnboardingStep]
    next_step: str | None = Field(description="What to do next, or null when onboarding is complete.")
    complete: bool


class MeResponse(BaseModel):
    id: uuid.UUID
    email: str
    first_name: str
    last_name: str
    email_verified: bool
    created_at: datetime
    profile: ProfileResponse
    kyc_status: KycStatus = Field(description="FR-05 status. Only `approved` unlocks money movement.")
    kyc_status_label: str = Field(examples=["Pending review"])
    onboarding: OnboardingResponse


class ActionEligibility(BaseModel):
    action: str
    label: str
    allowed: bool
    reason_code: str | None = Field(description="Error code the endpoint would return, e.g. kyc_required.")
    next_step: str | None


class LimitsResponse(BaseModel):
    tier: str = Field(examples=["tier_1_verified"])
    label: str
    single_transfer_max: Money
    daily_transfer_max: Money
    single_salary_payin_max: Money
    note: str


class EligibilityResponse(BaseModel):
    kyc_status: KycStatus
    allowed_before_verification: list[str]
    restricted_actions: list[ActionEligibility]
    limits: LimitsResponse
