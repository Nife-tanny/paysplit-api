"""The user's dedicated salary account (FR-07), stage 5.

Steps when a verified user asks for their account (POST /v1/salary-account):
1. Claim: under a lock on the user's row, create (or reuse) ONE salary_accounts row in
   "pending" with a fresh reference. Flutterwave does not refuse a repeated reference
   (it would open a second account), so this row + lock is what guarantees one account
   per user, even if the user taps the button twice.
2. Identity: ask the KYC provider (Didit) for the BVN/NIN it verified. Held in memory for
   this request only: never stored, never logged (Nife's decision, Dec 9).
3. Provider: open a static virtual account with that number and our reference.
4. Save the account number, bank and name; status "active". On failure: status "failed"
   with a reason, and the user can retry.
"""

import uuid
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.logging import get_logger
from app.db.base import utcnow
from app.models.kyc import KycVerification
from app.models.salary import IdentitySource, SalaryAccount, SalaryAccountStatus
from app.models.user import User
from app.providers.payments import PaymentProvider
from app.providers.types import CollectionAccount, IdentifierType, ProviderError, VerifiedIdentity
from app.providers.verification import VerificationProvider
from app.services import audit
from app.services.audit import RequestContext
from app.services.eligibility import RestrictedAction, ensure_allowed

logger = get_logger(__name__)

ACCOUNT_REFERENCE_PREFIX = "psva_"
# A "pending" row older than this is treated as an interrupted attempt and may be retried.
PENDING_TIMEOUT = timedelta(minutes=2)


def _reference(user_id: uuid.UUID, attempt: int) -> str:
    return f"{ACCOUNT_REFERENCE_PREFIX}{user_id.hex}_{attempt}"


def get_account(db: Session, user_id: uuid.UUID) -> SalaryAccount | None:
    return db.scalars(select(SalaryAccount).where(SalaryAccount.user_id == user_id)).one_or_none()


def _provider_unavailable() -> AppError:
    return AppError(
        "salary_account_provider_unavailable",
        "We couldn't create your salary account right now. Please try again in a few minutes.",
        status_code=503,
        headers={"Retry-After": "60"},
    )


@dataclass(frozen=True)
class Claim:
    account_id: uuid.UUID
    reference: str
    needs_provider: bool  # False = already active, nothing to do


def claim(db: Session, ctx: RequestContext, user: User, provider_name: str) -> Claim:
    ensure_allowed(user, RestrictedAction.RECEIVE_SALARY)  # second check inside the service
    db.execute(select(User.id).where(User.id == user.id).with_for_update())
    account = get_account(db, user.id)
    if account is not None and account.status == SalaryAccountStatus.ACTIVE.value:
        db.rollback()
        return Claim(account.id, account.reference, needs_provider=False)
    if account is not None and account.status == SalaryAccountStatus.PENDING.value:
        if utcnow() - account.updated_at < PENDING_TIMEOUT:
            db.rollback()
            raise AppError(
                "salary_account_pending", "Your salary account is being created. Try again in a minute.", 409
            )
    if account is None:
        account = SalaryAccount(
            user_id=user.id,
            provider=provider_name,
            status=SalaryAccountStatus.PENDING.value,
            attempts=1,
            reference=_reference(user.id, 1),
        )
        db.add(account)
    else:  # failed, or pending but interrupted: a new attempt with a NEW reference
        account.attempts += 1
        account.reference = _reference(user.id, account.attempts)
        account.status, account.failure_reason, account.provider = (
            SalaryAccountStatus.PENDING.value,
            None,
            provider_name,
        )
        account.updated_at = utcnow()
    db.flush()
    audit.record(
        db,
        ctx,
        "salary_account.requested",
        actor_type="user",
        actor_id=user.id,
        target_type="salary_account",
        target_id=account.id,
        details={"attempt": account.attempts},
    )
    db.commit()
    return Claim(account.id, account.reference, needs_provider=True)


def latest_approved_session(db: Session, user_id: uuid.UUID) -> str | None:
    return db.scalar(
        select(KycVerification.provider_session_id)
        .where(KycVerification.user_id == user_id, KycVerification.state == "approved")
        .order_by(KycVerification.decided_at.desc().nulls_last(), KycVerification.created_at.desc())
        .limit(1)
    )


def mark_failed(db: Session, ctx: RequestContext, account_id: uuid.UUID, reason: str) -> None:
    account = db.get(SalaryAccount, account_id)
    if account is None or account.status == SalaryAccountStatus.ACTIVE.value:
        db.rollback()
        return
    account.status, account.failure_reason = SalaryAccountStatus.FAILED.value, reason
    audit.record(
        db,
        ctx,
        "salary_account.failed",
        actor_type="user",
        actor_id=account.user_id,
        target_type="salary_account",
        target_id=account.id,
        details={"reason": reason, "attempt": account.attempts},
    )
    db.commit()


def mark_active(
    db: Session,
    ctx: RequestContext,
    account_id: uuid.UUID,
    collection: CollectionAccount,
    id_type: IdentifierType,
    source: IdentitySource,
) -> SalaryAccount:
    account = db.get(SalaryAccount, account_id)
    assert account is not None  # noqa: S101
    account.status = SalaryAccountStatus.ACTIVE.value
    account.provider_account_id = collection.provider_account_id[:100] or None
    account.account_number, account.account_name = collection.account_number, collection.account_name
    account.bank_name = collection.bank_name
    account.identity_type, account.identity_source = id_type.value, source.value
    account.activated_at = utcnow()
    audit.record(
        db,
        ctx,
        "salary_account.created",
        actor_type="user",
        actor_id=account.user_id,
        target_type="salary_account",
        target_id=account.id,
        details={"identity_type": id_type.value, "identity_source": source.value},
    )
    db.commit()
    return account


async def _identity(
    db: Session, user_id: uuid.UUID, verification: VerificationProvider, payments: PaymentProvider
) -> tuple[VerifiedIdentity, IdentitySource]:
    session_id = await run_in_threadpool(latest_approved_session, db, user_id)
    identity = await verification.get_verified_identity(session_id) if session_id else None
    if identity is not None:
        return identity, IdentitySource.DIDIT
    test_nin = get_settings().sandbox_test_nin
    if test_nin is not None and payments.is_test_mode:
        # SANDBOX ONLY: Didit's simulated approvals carry no number. Clearly labelled, never in live mode.
        logger.warning("salary_account_sandbox_identity_used")
        return VerifiedIdentity(IdentifierType.NIN, test_nin.get_secret_value()), IdentitySource.SANDBOX_TEST_NUMBER
    raise AppError(
        "reverify_with_bvn",
        "We couldn't read the BVN or NIN from your identity verification. Please verify again using your BVN.",
        status_code=409,
        details={"next_step": "Start a new verification: POST /v1/kyc/sessions with id_type bvn."},
    )


async def provision(
    db: Session,
    ctx: RequestContext,
    user: User,
    payments: PaymentProvider,
    verification: VerificationProvider,
) -> tuple[SalaryAccount, bool]:
    """Return (account, created_now). Safe to call repeatedly: an active account is returned as is."""
    user_id, first, last, email, phone = user.id, user.first_name, user.last_name, user.email, user.phone_e164 or ""
    ticket = await run_in_threadpool(claim, db, ctx, user, payments.name)
    if not ticket.needs_provider:
        return await run_in_threadpool(get_account, db, user_id), False  # type: ignore[return-value]
    try:
        identity, source = await _identity(db, user_id, verification, payments)
        collection = await payments.create_collection_account(
            ticket.reference, first_name=first, last_name=last, email=email, phone=phone, identity=identity
        )
    except AppError as exc:
        await run_in_threadpool(mark_failed, db, ctx, ticket.account_id, exc.code)
        raise
    except ProviderError as exc:
        logger.warning("salary_account_provider_error", reason=str(exc))
        await run_in_threadpool(mark_failed, db, ctx, ticket.account_id, "provider_unavailable")
        raise _provider_unavailable() from exc
    account = await run_in_threadpool(mark_active, db, ctx, ticket.account_id, collection, identity.id_type, source)
    return account, True
