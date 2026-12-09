"""Identity verification (KYC) business rules (FR-04, FR-05).

How a verification flows:
1. The user calls "start". We check they may start, ask the provider (through
   the VerificationProvider port, never Didit directly) for a session, and save
   it. The user opens the hosted URL and does BVN/NIN + liveness there.
2. The provider tells us the result by a signed webhook (or, if the webhook was
   missed, the user's "refresh" asks the provider). Both paths end in
   `apply_result`, so the rules below are applied the same way.
3. The user's status (FR-05) is ALWAYS the status of their newest verification,
   and is saved on the user row so every restricted endpoint can check it cheaply.

Rules that keep the status trustworthy:
- Late, out-of-order events are dropped: an event older than the last change we
  applied can't overwrite it (providers send events in parallel and retry them).
- A decision is final against progress updates: once a session is Approved or
  Rejected, an "In Progress" arriving late is ignored. Only a NEWER decision (a
  reviewer overturning it) or an approval expiry can change it, and that is audited.
- Duplicate webhooks are answered without doing anything (webhook_events table).

Network calls to the provider are made OUTSIDE database transactions, so a slow
provider never holds a database lock.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.logging import get_logger
from app.db.base import utcnow
from app.models.kyc import KycStatus, KycVerification
from app.models.user import User
from app.models.webhook_event import WebhookEventRecord
from app.providers.types import (
    IdentifierType,
    KycDeclineReason,
    KycResult,
    KycSession,
    KycSessionState,
    WebhookEvent,
    WebhookEventType,
)
from app.services import audit, notifications
from app.services.audit import SYSTEM_CONTEXT, RequestContext

logger = get_logger(__name__)

# Session state -> the user-facing status from FR-05.
STATE_TO_STATUS: dict[KycSessionState, KycStatus] = {
    KycSessionState.OPEN: KycStatus.IN_PROGRESS,
    KycSessionState.NEEDS_USER_ACTION: KycStatus.ACTION_REQUIRED,
    KycSessionState.IN_REVIEW: KycStatus.PENDING_REVIEW,
    KycSessionState.APPROVED: KycStatus.APPROVED,
    KycSessionState.REJECTED: KycStatus.REJECTED,
    # A failed BVN/NIN lookup is something the user can fix (Nife's decision, Dec 9).
    KycSessionState.LOOKUP_FAILED: KycStatus.ACTION_REQUIRED,
    KycSessionState.CLOSED: KycStatus.ACTION_REQUIRED,
    KycSessionState.APPROVAL_EXPIRED: KycStatus.REVERIFICATION_REQUIRED,
}

STATUS_LABELS: dict[KycStatus, str] = {
    KycStatus.NOT_STARTED: "Not started",
    KycStatus.IN_PROGRESS: "In progress",
    KycStatus.PENDING_REVIEW: "Pending review",
    KycStatus.ACTION_REQUIRED: "Action required",
    KycStatus.APPROVED: "Approved",
    KycStatus.REJECTED: "Rejected",
    KycStatus.REVERIFICATION_REQUIRED: "Re-verification required",
}

# The "clear next step" FR-05 asks for, per status.
NEXT_STEPS: dict[KycStatus, str | None] = {
    KycStatus.NOT_STARTED: "Start identity verification: POST /v1/kyc/sessions, then open the returned link.",
    KycStatus.IN_PROGRESS: "Finish verification on the link from POST /v1/kyc/sessions (calling it again resumes).",
    KycStatus.PENDING_REVIEW: "Your verification is being reviewed. No action needed; we'll update your status.",
    KycStatus.ACTION_REQUIRED: (
        "Your verification needs attention: GET /v1/kyc says why. Then call POST /v1/kyc/sessions to continue or retry."
    ),
    KycStatus.APPROVED: None,
    KycStatus.REJECTED: (
        "Verification was declined (GET /v1/kyc says why). Try again with POST /v1/kyc/sessions, or contact support."
    ),
    KycStatus.REVERIFICATION_REQUIRED: "Your verification has expired. Verify again with POST /v1/kyc/sessions.",
}

# What to tell the user for each decline reason (FR-05: "a clear next step").
REASON_MESSAGES: dict[KycDeclineReason, str] = {
    KycDeclineReason.ID_NOT_FOUND: (
        "We couldn't find a record for the BVN/NIN you entered. Check the number and start a new verification."
    ),
    KycDeclineReason.DETAILS_MISMATCH: (
        "The name or date of birth you entered doesn't match the record for that BVN/NIN. "
        "Enter them exactly as on your BVN/NIN record and start a new verification."
    ),
    KycDeclineReason.PROVIDER_UNAVAILABLE: (
        "The identity register couldn't be reached. This isn't your fault and doesn't use up an attempt. "
        "Please start a new verification later."
    ),
    KycDeclineReason.LIVENESS_FAILED: (
        "The selfie (liveness) check didn't pass. Use good light, face the camera, and try again, or contact support."
    ),
    KycDeclineReason.FACE_MISMATCH: (
        "Your selfie didn't match the photo on your identity record. Try again in good light, or contact support."
    ),
    KycDeclineReason.OTHER: "Your verification was declined. You can try again, or contact support.",
}

# Declines that are not the user's fault don't use up one of their attempts.
_FREE_RETRY_REASONS = (KycDeclineReason.PROVIDER_UNAVAILABLE.value,)


def reason_message(verification: KycVerification | None) -> str | None:
    if verification is None or verification.decline_reason is None:
        return None
    return REASON_MESSAGES[KycDeclineReason(verification.decline_reason)]


# Used only when two events carry the SAME timestamp: the further-along state wins.
_PROGRESS_RANK: dict[KycSessionState, int] = {
    KycSessionState.OPEN: 0,
    KycSessionState.NEEDS_USER_ACTION: 1,
    KycSessionState.IN_REVIEW: 2,
    KycSessionState.CLOSED: 3,
    KycSessionState.APPROVED: 4,
    KycSessionState.REJECTED: 4,
    KycSessionState.LOOKUP_FAILED: 4,
    KycSessionState.APPROVAL_EXPIRED: 5,
}

# Sessions the user can still continue on the hosted page (so "start" resumes them).
_RESUMABLE = (KycSessionState.OPEN, KycSessionState.NEEDS_USER_ACTION)


# --- Reading -----------------------------------------------------------------


def latest_verification(db: Session, user_id: uuid.UUID) -> KycVerification | None:
    return db.scalars(
        select(KycVerification)
        .where(KycVerification.user_id == user_id)
        .order_by(KycVerification.created_at.desc(), KycVerification.id.desc())
        .limit(1)
    ).one_or_none()


def list_verifications(db: Session, user_id: uuid.UUID) -> list[KycVerification]:
    return list(
        db.scalars(
            select(KycVerification)
            .where(KycVerification.user_id == user_id)
            .order_by(KycVerification.created_at.desc(), KycVerification.id.desc())
        )
    )


def attempts_used(db: Session, user_id: uuid.UUID) -> int:
    """Attempts that count toward the cap: every session except those the registry failed to answer."""
    return (
        db.scalar(
            select(func.count()).where(
                KycVerification.user_id == user_id,
                KycVerification.decline_reason.is_(None) | KycVerification.decline_reason.not_in(_FREE_RETRY_REASONS),
            )
        )
        or 0
    )


def is_resumable(verification: KycVerification, now: datetime | None = None) -> bool:
    if verification.session_state not in _RESUMABLE:
        return False
    return verification.expires_at is None or verification.expires_at > (now or utcnow())


def can_start_new(user: User, latest: KycVerification | None, used: int) -> bool:
    if user.is_kyc_approved or used >= get_settings().kyc_max_attempts or not user.has_profile:
        return False
    return latest is None or (latest.session_state is not KycSessionState.IN_REVIEW and not is_resumable(latest))


# --- Starting ----------------------------------------------------------------


def check_can_start(db: Session, user: User) -> KycVerification | None:
    """Step 1 of "start": refuse, or return a session the user can resume, or None (= create one)."""
    if not user.has_profile:
        raise AppError(
            "profile_incomplete",
            "Add your country and phone number first (PUT /v1/me/profile).",
            status_code=409,
        )
    if user.is_kyc_approved:
        raise AppError("kyc_already_approved", "Your identity is already verified.", status_code=409)

    latest = latest_verification(db, user.id)
    if latest is not None and latest.session_state is KycSessionState.IN_REVIEW:
        raise AppError(
            "kyc_in_review", "Your verification is being reviewed. Please wait for the result.", status_code=409
        )
    if latest is not None and is_resumable(latest):
        return latest  # FR-04: return to an incomplete verification without starting over

    _ensure_attempts_left(attempts_used(db, user.id))
    db.rollback()  # end the read transaction before the (slow) provider call
    return None


def _ensure_attempts_left(used: int) -> None:
    limit = get_settings().kyc_max_attempts
    if used >= limit:
        raise AppError(
            "kyc_attempts_exhausted",
            f"You have used all {limit} verification attempts. Please contact support.",
            status_code=409,
            details={"attempts_used": used, "attempts_allowed": limit},
        )


def record_started_session(
    db: Session, ctx: RequestContext, user: User, session: KycSession, id_type: IdentifierType | None
) -> tuple[KycVerification, bool]:
    """Step 3 of "start" (after the provider call): save the session. Returns (verification, resumed)."""
    db.execute(select(User.id).where(User.id == user.id).with_for_update())

    existing = db.scalars(
        select(KycVerification).where(
            KycVerification.provider == session.provider,
            KycVerification.provider_session_id == session.provider_session_id,
        )
    ).one_or_none()
    if existing is not None:
        # The provider handed back a session we already know (it resumes unfinished
        # sessions), or a parallel request saved it a moment ago. Never record it twice.
        if existing.user_id != user.id:
            raise AppError("kyc_session_conflict", "Verification session mismatch.", status_code=409)
        existing.hosted_url = session.hosted_url
        existing.expires_at = session.expires_at or existing.expires_at
        verification, resumed = existing, True
    else:
        _ensure_attempts_left(attempts_used(db, user.id))  # re-checked under the lock (parallel starts)
        verification = KycVerification(
            user_id=user.id,
            provider=session.provider,
            provider_session_id=session.provider_session_id,
            requested_id_type=id_type.value if id_type else None,
            state=session.state.value,
            provider_status=session.provider_status,
            hosted_url=session.hosted_url,
            expires_at=session.expires_at,
            # Unknown until the provider tells us: we never compare OUR clock with the provider's.
            provider_updated_at=None,
        )
        db.add(verification)
        db.flush()
        resumed = False

    old_status, new_status = _sync_user_status(db, user)
    audit.record(
        db,
        ctx,
        "kyc.session_started",
        actor_type="user",
        actor_id=user.id,
        target_type="kyc_verification",
        target_id=verification.id,
        details={
            "provider": session.provider,
            "resumed": resumed,
            "id_type": id_type.value if id_type else None,
            "user_status_from": old_status,
            "user_status_to": new_status,
        },
    )
    db.commit()
    return verification, resumed


# --- Applying results (webhook and refresh) ------------------------------------


def transition_allowed(current: KycSessionState, new: KycSessionState) -> bool:
    """Can a session move from `current` to `new`? (Timestamps are checked separately.)"""
    if current.is_decided:
        # Final against progress updates. A newer decision (manual review) or expiry may follow.
        return new.is_decided or new is KycSessionState.APPROVAL_EXPIRED
    if current in (KycSessionState.CLOSED, KycSessionState.APPROVAL_EXPIRED):
        # Nothing reopens a closed session; only a (late) decision can still arrive.
        return new.is_decided
    return True


def apply_result(
    db: Session,
    ctx: RequestContext,
    verification: KycVerification,
    *,
    new_state: KycSessionState,
    provider_status: str,
    occurred_at: datetime | None,
    source: str,
    reason: KycDeclineReason | None = None,
) -> str:
    """Apply a provider result to a LOCKED verification row. Returns what happened (an outcome code).

    `occurred_at` is the provider's own "last changed" time (from the webhook), or
    None when we don't know it (a polled answer). The caller holds the row lock and commits.
    """
    current = verification.session_state
    last = verification.provider_updated_at
    if occurred_at is not None and last is not None:
        if occurred_at < last:
            return "ignored_stale"
        if occurred_at == last and _PROGRESS_RANK[new_state] < _PROGRESS_RANK[current]:
            return "ignored_stale"
    new_reason = reason.value if reason else None
    if (
        new_state is current
        and provider_status == verification.provider_status
        and new_reason == verification.decline_reason
    ):
        return "unchanged"
    if not transition_allowed(current, new_state):
        return "ignored_final"

    verification.state = new_state.value
    verification.provider_status = provider_status
    verification.decline_reason = new_reason
    if occurred_at is not None:
        verification.provider_updated_at = occurred_at
    if new_state.is_decided:
        verification.decided_at = utcnow()

    user = db.get(User, verification.user_id)
    assert user is not None  # noqa: S101 (foreign key guarantees it)
    old_status, new_status = _sync_user_status(db, user)
    audit.record(
        db,
        ctx,
        "kyc.status_changed",
        actor_type="system",
        target_type="kyc_verification",
        target_id=verification.id,
        details={
            "user_id": str(user.id),
            "source": source,
            "from": current.value,
            "to": new_state.value,
            "provider_status": provider_status,
            "reason": new_reason,
            "user_status_from": old_status,
            "user_status_to": new_status,
        },
    )
    if old_status != new_status:
        _notify_status(db, user, verification, KycStatus(new_status))
    logger.info("kyc_status_changed", source=source, from_state=current.value, to_state=new_state.value)
    return "applied"


# What the user is told when their verification status changes (FR-24 "verification result").
# No identity data: never the BVN/NIN, the name on record or the provider's raw answer.
_STATUS_NOTICES: dict[KycStatus, tuple[str, str]] = {
    KycStatus.APPROVED: (
        "You're verified",
        "Your identity verification was approved. You can now activate split rules, get your salary "
        "account and send transfers.",
    ),
    KycStatus.ACTION_REQUIRED: (
        "Your verification needs attention",
        "We couldn't finish verifying your identity.",
    ),
    KycStatus.REJECTED: (
        "Your verification was not approved",
        "Your identity verification was not approved, so salary collection, split rules and transfers stay "
        "locked. You can start a new verification if you have attempts left, or contact support.",
    ),
    KycStatus.PENDING_REVIEW: (
        "Your verification is being reviewed",
        "Your identity verification is being checked by a person. We'll tell you as soon as there's a result.",
    ),
    KycStatus.REVERIFICATION_REQUIRED: (
        "Please verify your identity again",
        "Your earlier verification is no longer valid. Start a new verification to keep using salary "
        "collection, split rules and transfers.",
    ),
}


def _notify_status(db: Session, user: User, verification: KycVerification, status: KycStatus) -> None:
    notice = _STATUS_NOTICES.get(status)
    if notice is None:  # not_started / in_progress: nothing to tell
        return
    title, body = notice
    if status is KycStatus.ACTION_REQUIRED:
        reason = reason_message(verification)
        body = f"{body} {reason}" if reason else f"{body} Start a new verification to try again."
    notifications.notify_safely(
        db,
        user_id=user.id,
        kind="verification_result",
        title=title,
        body=body,
        dedupe_key=f"kyc:{verification.id}:{status.value}",
        data={"kyc_status": status.value, "reason": verification.decline_reason},
    )


def _sync_user_status(db: Session, user: User) -> tuple[str, str]:
    """Set the user's status from their newest verification. Returns (old, new)."""
    latest = latest_verification(db, user.id)
    new = STATE_TO_STATUS[latest.session_state] if latest else KycStatus.NOT_STARTED
    old = user.kyc_status
    if old != new.value:
        user.kyc_status = new.value
        user.kyc_status_changed_at = utcnow()
        if new is KycStatus.APPROVED:
            user.kyc_approved_at = utcnow()
    return old, new.value


def _lock_verification(db: Session, verification_id: uuid.UUID) -> KycVerification:
    """Locks in a fixed order (user row, then verification) so parallel updates can't deadlock."""
    user_id = db.scalar(select(KycVerification.user_id).where(KycVerification.id == verification_id))
    db.execute(select(User.id).where(User.id == user_id).with_for_update())
    return db.scalars(
        select(KycVerification)
        .where(KycVerification.id == verification_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one()


def apply_refresh(db: Session, ctx: RequestContext, verification_id: uuid.UUID, result: KycResult) -> str:
    """Save the provider's answer to GET status (the user's refresh, or a stage 8 reconciliation job)."""
    verification = _lock_verification(db, verification_id)
    if result.user_reference is not None and result.user_reference != str(verification.user_id):
        db.rollback()
        logger.warning("kyc_refresh_user_mismatch")
        return "ignored_user_mismatch"
    # The polled answer has no "changed at" time from the provider, so occurred_at is None:
    # the decision-is-final rule still applies, and we never mix our clock with theirs.
    outcome = apply_result(
        db,
        ctx,
        verification,
        new_state=result.state,
        provider_status=result.provider_status,
        occurred_at=None,
        source="refresh",
        reason=result.reason,
    )
    db.commit()
    return outcome


@dataclass(frozen=True)
class WebhookOutcome:
    outcome: str
    duplicate: bool = False


def handle_webhook_event(db: Session, event: WebhookEvent) -> WebhookOutcome:
    """Record a verified provider webhook once, and apply it if it's a KYC update for a session we know."""
    # Claim the event first. If another copy of the same event is being processed right
    # now, this INSERT waits for it to finish and then inserts nothing: a duplicate.
    claimed = db.scalar(
        insert(WebhookEventRecord)
        .values(
            id=uuid.uuid4(),
            provider=event.provider,
            dedupe_key=event.dedupe_key[:200],
            event_type=event.type.value,
            outcome="received",
            provider_status=(event.data.get("provider_status") or None),
            received_at=utcnow(),
        )
        .on_conflict_do_nothing(constraint="uq_webhook_events_provider_dedupe_key")
        .returning(WebhookEventRecord.id)
    )
    if claimed is None:
        db.rollback()
        return WebhookOutcome("duplicate", duplicate=True)

    outcome, target_id = _process_kyc_event(db, event)
    record = db.get(WebhookEventRecord, claimed)
    assert record is not None  # noqa: S101
    record.outcome = outcome
    if target_id is not None:
        record.target_type, record.target_id = "kyc_verification", target_id
    db.commit()
    return WebhookOutcome(outcome)


def _process_kyc_event(db: Session, event: WebhookEvent) -> tuple[str, uuid.UUID | None]:
    if event.type is not WebhookEventType.KYC_UPDATED:
        return "ignored_type", None
    raw_state = event.data.get("state")
    if raw_state is None:
        return "ignored_unknown_status", None

    verification_id = db.scalar(
        select(KycVerification.id).where(
            KycVerification.provider == event.provider,
            KycVerification.provider_session_id == str(event.data.get("session_id")),
        )
    )
    if verification_id is None:
        # e.g. a session created by the sandbox check script or the provider console.
        return "ignored_unknown_session", None

    verification = _lock_verification(db, verification_id)
    vendor_data = event.data.get("vendor_data")
    if vendor_data is not None and vendor_data != str(verification.user_id):
        logger.warning("kyc_webhook_user_mismatch")
        return "ignored_user_mismatch", verification.id

    outcome = apply_result(
        db,
        SYSTEM_CONTEXT,
        verification,
        new_state=KycSessionState(raw_state),
        provider_status=str(event.data.get("provider_status") or ""),
        occurred_at=event.occurred_at,
        source="webhook",
        reason=KycDeclineReason(event.data["reason"]) if event.data.get("reason") else None,
    )
    return outcome, verification.id
