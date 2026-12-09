"""Identity verification (KYC) records (FR-04, FR-05).

One `kyc_verifications` row per verification SESSION at the provider (Didit).
A user can have several over time (e.g. a session expired, so they started
again), and the newest one decides the user's status.

What we do NOT store: the BVN/NIN number, names or dates of birth from the
provider, or face images. The user types the number on Didit's page; Didit
keeps it. That is the strongest form of "masked": we have nothing to leak.
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, Timestamps, UUIDPrimaryKey
from app.providers.types import KycDeclineReason, KycSessionState


class KycStatus(StrEnum):
    """The user-facing verification status, exactly the list in FR-05."""

    NOT_STARTED = "not_started"
    IN_PROGRESS = "in_progress"
    PENDING_REVIEW = "pending_review"
    ACTION_REQUIRED = "action_required"
    APPROVED = "approved"
    REJECTED = "rejected"
    REVERIFICATION_REQUIRED = "reverification_required"


KYC_STATUS_SQL = ", ".join(f"'{s.value}'" for s in KycStatus)
_STATE_SQL = ", ".join(f"'{s.value}'" for s in KycSessionState)
_REASON_SQL = ", ".join(f"'{r.value}'" for r in KycDeclineReason)


class KycVerification(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "kyc_verifications"
    __table_args__ = (
        # The same provider session can't be recorded twice (two parallel "start" calls,
        # or Didit handing back the unfinished session we already know).
        UniqueConstraint("provider", "provider_session_id", name="uq_kyc_verifications_provider_session"),
        CheckConstraint(f"state IN ({_STATE_SQL})", name="state_valid"),
        CheckConstraint(f"decline_reason IS NULL OR decline_reason IN ({_REASON_SQL})", name="decline_reason_valid"),
        CheckConstraint("requested_id_type IS NULL OR requested_id_type IN ('bvn', 'nin')", name="id_type_valid"),
        Index("ix_kyc_verifications_user_created", "user_id", "created_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    provider: Mapped[str] = mapped_column(String(30), nullable=False)
    provider_session_id: Mapped[str] = mapped_column(String(100), nullable=False)
    # What the user said they'd use (BVN or NIN). Only the TYPE, never the number.
    requested_id_type: Mapped[str | None] = mapped_column(String(3))
    state: Mapped[str] = mapped_column(String(20), nullable=False)
    # The provider's own word (e.g. "In Review"), for support and debugging.
    provider_status: Mapped[str] = mapped_column(String(30), nullable=False)
    # The provider's page for this session. Only ever shown to its owner.
    hosted_url: Mapped[str] = mapped_column(String(500), nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # When the provider says the status last changed. Used to drop late, out-of-order events.
    provider_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Why it was declined (e.g. "id_not_found"), never the details themselves.
    decline_reason: Mapped[str | None] = mapped_column(String(30))

    @property
    def session_state(self) -> KycSessionState:
        return KycSessionState(self.state)
