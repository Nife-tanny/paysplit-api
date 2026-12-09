"""Request and response shapes for /v1/kyc."""

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.models.kyc import KycStatus
from app.providers.types import IdentifierType, KycCheckStatus, KycDeclineReason, KycSessionState


class StartKycRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id_type: IdentifierType | None = Field(
        default=None,
        description="BVN or NIN: the identifier you will use (one is enough, FR-04). Optional. "
        "The NUMBER itself is typed on the provider's secure page, never sent to PaySplit.",
    )


class KycVerificationResponse(BaseModel):
    id: uuid.UUID
    provider: str = Field(examples=["didit"])
    provider_session_id: str = Field(description="The provider's id for this session (for support and testing).")
    state: KycSessionState = Field(description="Provider-neutral session state.")
    check_status: KycCheckStatus = Field(description="Normalized result: pending, in_review, approved or rejected.")
    provider_status: str = Field(description="The provider's own wording, for support.", examples=["In Review"])
    requested_id_type: IdentifierType | None
    decline_reason: KycDeclineReason | None = Field(
        description="Why it was declined: id_not_found, details_mismatch, provider_unavailable (these three mean "
        "'fix it and retry', status action_required), liveness_failed, face_mismatch or other (status rejected)."
    )
    created_at: datetime
    updated_at: datetime
    decided_at: datetime | None
    expires_at: datetime | None


class StartKycResponse(BaseModel):
    verification_id: uuid.UUID
    kyc_status: KycStatus
    hosted_url: str = Field(
        description="Open this link to do BVN/NIN + liveness on the provider's page. Personal to you: don't share it."
    )
    expires_at: datetime | None
    resumed: bool = Field(description="True when an unfinished verification was resumed instead of a new one created.")
    next_step: str | None


class KycStatusResponse(BaseModel):
    kyc_status: KycStatus
    kyc_status_label: str
    next_step: str | None
    reason_message: str | None = Field(description="Plain-language reason when the latest attempt was declined.")
    can_start_new: bool = Field(description="Whether POST /v1/kyc/sessions would create a NEW attempt.")
    resume_url: str | None = Field(description="Link to continue an unfinished verification, if there is one.")
    attempts_used: int
    attempts_allowed: int
    current: KycVerificationResponse | None
    history: list[KycVerificationResponse]


class RefreshKycResponse(BaseModel):
    kyc_status: KycStatus
    outcome: str = Field(description="applied, unchanged, ignored_stale or ignored_final.")
    current: KycVerificationResponse


class KycReturnResponse(BaseModel):
    message: str
