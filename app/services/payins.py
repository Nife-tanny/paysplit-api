"""Incoming salary payments (FR-07, FR-32), stage 5.

The one rule: a payment is credited ONLY after the provider's own verify API says it
succeeded, with the amount and currency the provider reports (never what a webhook
body claims). Then it is recorded once:
- a transaction-scoped advisory lock serialises everything about one provider
  transaction id (two webhook copies + an admin "check now" can't interleave);
- UNIQUE (provider, provider_transaction_id) on salary_payments;
- the ledger reference "salary:<provider>:<transaction id>" (UNIQUE in the ledger).

Matching a payment to a user uses OUR reference (tx_ref): a salary account's
reference (employer paid into the account) or an admin pay-in's reference.

Over-limit pay-ins and pay-ins for users who are no longer verified are still
credited (the money is theirs and has arrived) but marked split_eligible = false,
so the automatic split (stage 6) leaves them in the salary account for review.

After a credit is committed, the automatic split runs (services/splits.py).
"""

import hashlib
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.core.logging import get_logger
from app.db.base import utcnow
from app.models.salary import PaymentSource, PaymentStatus, SalaryAccount, SalaryAccountStatus, SalaryPayment
from app.models.user import User
from app.providers.types import PayinResult, PayinStatus, WebhookEvent
from app.schemas.common import format_kobo
from app.services import audit, ledger, limits, notifications, splits, webhook_events
from app.services.audit import SYSTEM_CONTEXT, RequestContext

logger = get_logger(__name__)

ADMIN_REFERENCE_PREFIX = "psadm_"
SUPPORTED_CURRENCY = "NGN"
# An admin pay-in the provider still doesn't know after this long is marked failed.
ADMIN_PAYIN_GIVE_UP_AFTER = timedelta(minutes=30)


def ledger_reference(provider: str, provider_transaction_id: str) -> str:
    return f"salary:{provider}:{provider_transaction_id}"


@dataclass(frozen=True)
class PayinOutcome:
    outcome: str  # credited, duplicate, failed, still_pending, unmatched, currency_not_supported
    payment_id: uuid.UUID | None = None


def _lock_provider_transaction(db: Session, provider: str, transaction_id: str) -> None:
    # pg_advisory_xact_lock: a lock on a NUMBER (here a hash of the provider's transaction id),
    # released automatically at commit/rollback. Concurrent handlers of the same payment queue up.
    key = int.from_bytes(hashlib.sha256(f"payin:{provider}:{transaction_id}".encode()).digest()[:8], "big", signed=True)
    db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})


def _hold_reason(user: User, amount_kobo: int) -> str | None:
    if not user.is_kyc_approved:
        return "user_not_verified"
    if not limits.payin_within_limit(user, amount_kobo):
        return "over_payin_limit"
    return None


def apply_payin(db: Session, result: PayinResult, *, confirmed_by: str) -> PayinOutcome:
    """Record a provider-verified payment. Idempotent. The caller commits."""
    reference = result.reference or ""
    is_admin = reference.startswith(ADMIN_REFERENCE_PREFIX)
    _lock_provider_transaction(db, result.provider, result.provider_transaction_id)

    admin_payment: SalaryPayment | None = None
    account: SalaryAccount | None = None
    if is_admin:
        admin_payment = db.scalars(
            select(SalaryPayment)
            .where(SalaryPayment.source == PaymentSource.ADMIN_PAYIN.value, SalaryPayment.reference == reference)
            .with_for_update()
        ).one_or_none()
        if admin_payment is None:
            return PayinOutcome("unmatched")
    else:
        account = db.scalars(select(SalaryAccount).where(SalaryAccount.reference == reference)).one_or_none()
        if account is None or account.status != SalaryAccountStatus.ACTIVE.value:
            logger.warning("payin_unmatched", provider=result.provider, transaction_id=result.provider_transaction_id)
            return PayinOutcome("unmatched")

    existing = db.scalars(
        select(SalaryPayment).where(
            SalaryPayment.provider == result.provider,
            SalaryPayment.provider_transaction_id == result.provider_transaction_id,
        )
    ).one_or_none()
    if existing is not None and existing.status == PaymentStatus.CONFIRMED.value:
        return PayinOutcome("duplicate", existing.id)
    if admin_payment is not None and admin_payment.status == PaymentStatus.CONFIRMED.value:
        return PayinOutcome("duplicate", admin_payment.id)

    if result.status is PayinStatus.PENDING:
        return PayinOutcome("still_pending", admin_payment.id if admin_payment else None)
    if result.status is PayinStatus.FAILED:
        if admin_payment is not None and admin_payment.status == PaymentStatus.PENDING.value:
            admin_payment.status, admin_payment.provider_status = PaymentStatus.FAILED.value, result.provider_status
            admin_payment.provider_transaction_id = result.provider_transaction_id
        return PayinOutcome("failed", admin_payment.id if admin_payment else None)
    if result.amount.currency != SUPPORTED_CURRENCY:
        logger.warning("payin_currency_not_supported", currency=result.amount.currency)
        return PayinOutcome("currency_not_supported")

    payment = admin_payment or existing
    user_id = admin_payment.user_id if admin_payment else account.user_id  # type: ignore[union-attr]
    if payment is None:
        payment = SalaryPayment(
            user_id=user_id,
            salary_account_id=account.id if account else None,
            provider=result.provider,
            source=PaymentSource.VIRTUAL_ACCOUNT.value,
            status=PaymentStatus.PENDING.value,
            reference=reference,
            amount_kobo=result.amount.amount_minor,
        )
        db.add(payment)

    # The provider's verified amount is the truth, even if an admin asked for something else.
    amount, fee = result.amount.amount_minor, min(result.fee_kobo, max(result.amount.amount_minor - 1, 0))
    posted = ledger.record_salary_receipt(
        db,
        user_id=user_id,
        amount_kobo=amount,
        fee_kobo=fee,
        reference=ledger_reference(result.provider, result.provider_transaction_id),
        details={"source": payment.source, "provider": result.provider},
    )
    user = db.get(User, user_id)
    assert user is not None  # noqa: S101
    hold = _hold_reason(user, amount)
    payment.provider_transaction_id = result.provider_transaction_id
    payment.amount_kobo, payment.fee_kobo, payment.currency = amount, fee, result.amount.currency
    payment.status, payment.provider_status = PaymentStatus.CONFIRMED.value, result.provider_status
    payment.ledger_transaction_id = posted.transaction.id
    payment.confirmed_at, payment.confirmed_by = utcnow(), confirmed_by
    payment.split_eligible, payment.hold_reason = hold is None, hold
    db.flush()
    audit.record(
        db,
        SYSTEM_CONTEXT,
        "salary.received",
        actor_type="system",
        target_type="salary_payment",
        target_id=payment.id,
        details={"amount_kobo": amount, "fee_kobo": fee, "source": payment.source, "held": hold},
    )
    _notify_received(db, payment, hold)
    return PayinOutcome("credited", payment.id)


def _notify_received(db: Session, payment: SalaryPayment, hold: str | None) -> None:
    """FR-24 "salary received". Written in the credit's own transaction (once per payment)."""
    amount = format_kobo(payment.amount_kobo, payment.currency)
    lines = [f"{amount} arrived in your PaySplit salary account."]
    if payment.fee_kobo:
        lines.append(f"The provider's collection fee was {format_kobo(payment.fee_kobo, payment.currency)}.")
    if payment.source == PaymentSource.ADMIN_PAYIN.value:
        lines.append("This is a sandbox test pay-in started by a PaySplit admin, not a real salary.")
    if hold:
        why = "your identity isn't verified" if hold == "user_not_verified" else "it is above your pay-in limit"
        lines.append(
            f"It is held for review and won't be split automatically, because {why}. "
            "Nothing is lost: it stays in your salary account."
        )
    else:
        lines.append("Your active split rules run automatically now. You'll get the split result next.")
    notifications.notify_safely(
        db,
        user_id=payment.user_id,
        kind="salary_received",
        title=f"Salary received: {amount}",
        body="\n".join(lines),
        dedupe_key=f"salary:{payment.id}",
        data={
            "salary_payment_id": str(payment.id),
            "amount_kobo": payment.amount_kobo,
            "test_payin": payment.source == PaymentSource.ADMIN_PAYIN.value,
            "held": hold is not None,
        },
    )


def _payment_id_for(db: Session, result: PayinResult) -> uuid.UUID | None:
    return db.scalar(
        select(SalaryPayment.id).where(
            SalaryPayment.provider == result.provider,
            SalaryPayment.provider_transaction_id == result.provider_transaction_id,
            SalaryPayment.status == PaymentStatus.CONFIRMED.value,
        )
    )


def replay_if_recorded(db: Session, event: WebhookEvent) -> PayinOutcome | None:
    """A repeat delivery of an event we already recorded: answer "duplicate" WITHOUT asking the provider.

    Flutterwave re-sends events it thinks failed. Answering those from our own records means a
    provider outage can't turn an already-processed event into a 503 (and yet another retry).
    The split is re-run (a no-op if it already ran) in case the first delivery was interrupted.
    """
    record = webhook_events.find(db, event.provider, event.dedupe_key)
    db.rollback()  # end the read transaction
    if record is None:
        return None
    payment_id = record.target_id if record.target_type == "salary_payment" else None
    outcome = PayinOutcome("duplicate", payment_id)
    _split_after_credit(db, outcome)
    return outcome


def handle_webhook(db: Session, event: WebhookEvent, result: PayinResult) -> PayinOutcome:
    """A verified provider webhook + the provider's verify answer. Recorded once, then applied."""
    record_id = webhook_events.claim(db, event)
    if record_id is None:
        db.rollback()
        outcome = PayinOutcome("duplicate", _payment_id_for(db, result))
        _split_after_credit(db, outcome)  # a retried notification also finishes an interrupted split
        return outcome
    outcome = apply_payin(db, result, confirmed_by="webhook")
    webhook_events.finish(db, record_id, outcome.outcome, "salary_payment", outcome.payment_id)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()  # a concurrent handler recorded the same payment first
        outcome = PayinOutcome("duplicate", _payment_id_for(db, result))
    _split_after_credit(db, outcome)
    return outcome


def _split_after_credit(db: Session, outcome: PayinOutcome) -> None:
    """FR-18: a confirmed salary triggers the automatic split, in its own transaction AFTER the
    credit is committed (a split problem can never undo a credit). A duplicate notification
    re-runs it too: if the first attempt was interrupted this finishes it, otherwise it's a no-op."""
    if outcome.outcome in ("credited", "duplicate"):
        splits.run_automatic_safely(db, outcome.payment_id)


# --- Admin pay-in (FR-32) ---------------------------------------------------


def fingerprint(user_id: uuid.UUID, amount_kobo: int) -> str:
    return hashlib.sha256(f"{user_id}:{amount_kobo}".encode()).hexdigest()


def start_admin_payin(
    db: Session,
    ctx: RequestContext,
    admin_id: uuid.UUID,
    *,
    user_id: uuid.UUID,
    amount_kobo: int,
    idempotency_key: str,
    provider_test_mode: bool,
) -> tuple[SalaryPayment, bool]:
    """Create the pending pay-in row. Returns (payment, created). Same key + same body = same payment."""
    if not provider_test_mode:
        # FR-32: admin test activity must never look like a live customer salary.
        raise AppError(
            "admin_payin_test_mode_only", "Admin pay-ins only work with the payment provider's test keys.", 409
        )
    request_fp = fingerprint(user_id, amount_kobo)

    def replay() -> tuple[SalaryPayment, bool] | None:
        found = db.scalars(
            select(SalaryPayment).where(
                SalaryPayment.admin_id == admin_id, SalaryPayment.idempotency_key == idempotency_key
            )
        ).one_or_none()
        if found is None:
            return None
        if found.request_fingerprint != request_fp:
            raise AppError(
                "idempotency_key_reused", "This Idempotency-Key was already used for a different request.", 409
            )
        return found, False

    earlier = replay()
    if earlier is not None:
        return earlier
    user = db.get(User, user_id)
    if user is None:
        raise AppError("not_found", "User not found.", status_code=404)
    if not user.is_kyc_approved:
        raise AppError("user_not_verified", "Pay-ins can only go to users whose identity is verified.", 409)
    account = db.scalars(select(SalaryAccount).where(SalaryAccount.user_id == user_id)).one_or_none()
    if account is None or account.status != SalaryAccountStatus.ACTIVE.value:
        raise AppError("no_salary_account", "This user has no active salary account yet.", 409)
    if not limits.payin_within_limit(user, amount_kobo):
        raise AppError("over_payin_limit", "The amount is above the user's single pay-in limit.", 422)

    payment = SalaryPayment(
        user_id=user_id,
        salary_account_id=account.id,
        provider=account.provider,
        source=PaymentSource.ADMIN_PAYIN.value,
        status=PaymentStatus.PENDING.value,
        reference=f"{ADMIN_REFERENCE_PREFIX}{uuid.uuid4().hex}",
        amount_kobo=amount_kobo,
        admin_id=admin_id,
        idempotency_key=idempotency_key,
        request_fingerprint=request_fp,
    )
    db.add(payment)
    db.flush()
    audit.record(
        db,
        ctx,
        "admin.salary_payin_started",
        actor_type="admin",
        actor_id=admin_id,
        target_type="salary_payment",
        target_id=payment.id,
        details={"user_id": str(user_id), "amount_kobo": amount_kobo},
    )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()  # the same key arrived twice at once: return the one that won
        again = replay()
        if again is None:
            raise
        return again
    return payment, True


def mark_admin_payin_unknown(db: Session, payment_id: uuid.UUID) -> SalaryPayment:
    """The provider doesn't know this pay-in. Give up (failed) once it is old enough."""
    payment = db.get(SalaryPayment, payment_id)
    assert payment is not None  # noqa: S101
    if payment.status == PaymentStatus.PENDING.value and utcnow() - payment.created_at > ADMIN_PAYIN_GIVE_UP_AFTER:
        payment.status, payment.provider_status = PaymentStatus.FAILED.value, "not_found_at_provider"
        db.commit()
    return payment


def apply_admin_check(db: Session, ctx: RequestContext, admin_id: uuid.UUID, result: PayinResult) -> PayinOutcome:
    outcome = apply_payin(db, result, confirmed_by="admin_check")
    audit.record(
        db,
        ctx,
        "admin.salary_payin_checked",
        actor_type="admin",
        actor_id=admin_id,
        target_type="salary_payment",
        target_id=outcome.payment_id,
        details={"outcome": outcome.outcome},
    )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        outcome = PayinOutcome("duplicate", outcome.payment_id)
    _split_after_credit(db, outcome)
    return outcome


def apply_reconciled(db: Session, result: PayinResult) -> PayinOutcome:
    """The scheduler asked the provider about a pending pay-in and got an answer (stage 8).
    Same path as the admin "check" button, but the actor is the system."""
    outcome = apply_payin(db, result, confirmed_by="reconcile")
    audit.record(
        db,
        SYSTEM_CONTEXT,
        "system.salary_payin_reconciled",
        actor_type="system",
        target_type="salary_payment",
        target_id=outcome.payment_id,
        details={"outcome": outcome.outcome},
    )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        outcome = PayinOutcome("duplicate", outcome.payment_id)
    _split_after_credit(db, outcome)
    return outcome


def pending_admin_payins(db: Session, *, created_before: datetime, limit: int) -> list[tuple[uuid.UUID, str, str]]:
    """(payment id, reference, user country) of admin pay-ins still waiting for the provider."""
    rows = db.execute(
        select(SalaryPayment.id, SalaryPayment.reference, User.country)
        .join(User, User.id == SalaryPayment.user_id)
        .where(
            SalaryPayment.source == PaymentSource.ADMIN_PAYIN.value,
            SalaryPayment.status == PaymentStatus.PENDING.value,
            SalaryPayment.created_at < created_before,
        )
        .order_by(SalaryPayment.created_at)
        .limit(limit)
    ).all()
    return [(payment_id, reference or "", country or "NG") for payment_id, reference, country in rows]


def get_payment(db: Session, payment_id: uuid.UUID) -> SalaryPayment:
    payment = db.get(SalaryPayment, payment_id)
    if payment is None:
        raise AppError("not_found", "Salary payment not found.", status_code=404)
    return payment


def list_payments(
    db: Session, *, user_id: uuid.UUID | None, status: PaymentStatus | None, limit: int, offset: int
) -> tuple[list[SalaryPayment], int]:
    filters: list[Any] = []
    if user_id is not None:
        filters.append(SalaryPayment.user_id == user_id)
    if status is not None:
        filters.append(SalaryPayment.status == status.value)
    total = db.scalar(select(func.count()).select_from(SalaryPayment).where(*filters)) or 0
    rows = db.scalars(
        select(SalaryPayment)
        .where(*filters)
        .order_by(SalaryPayment.created_at.desc(), SalaryPayment.id)
        .limit(limit)
        .offset(offset)
    ).all()
    return list(rows), int(total)
