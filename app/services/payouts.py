"""Beneficiary payouts: sending, retrying and reconciling bank transfers (FR-28), stage 7.

The split engine (stage 6) sets beneficiary money aside in the ledger (payouts_in_transit) and
creates one `payouts` row per beneficiary allocation, in the same database transaction. This
module sends those transfers and follows them until they are final.

The rules, in plain words:
1. Write it down BEFORE calling the provider. Each send is recorded as "in flight" and committed
   first, so a crash in the middle of a call is never forgotten: the next run sees the in-flight
   attempt and asks the provider what happened instead of sending again.
2. Unsure? Ask, don't resend. After a timeout (or anything unclear) the next step is always a
   status check by reference (reconciliation), never a new transfer (FR-18, FR-28).
3. One reference per instruction until the provider says it failed. A resend after "the provider
   has no record of it" uses the SAME reference, which the provider would refuse if it did have
   it: so a beneficiary can't be paid twice. A NEW reference (<reference>_r2, _r3) is used only
   when we are sure the old one will never pay (the provider said failed, or we never reached it).
4. At most MAX_SEND_ATTEMPTS sends, with a growing wait between them. Every send and every status
   check is a payout_attempts row (FR-28: retry attempts and outcomes are recorded).
5. Money follows the final status: success settles payouts_in_transit -> provider_cash; final
   failure posts a REVERSAL that returns the money to the salary account (FR-27: never an edit).
   The allocation and the split's overall status (FR-19) are updated in the same transaction.
6. Final means final. A late or out-of-order answer never moves success/failed back; an answer
   that CONTRADICTS a final status is flagged for review (needs_review_reason), not applied.

Concurrency: the worker picks due payouts with SELECT ... FOR UPDATE SKIP LOCKED and gives
itself a short lease (next_action_at in the future) before calling the provider, so two workers
(or a worker and a webhook) never send the same payout at once. Finishing a payout locks the
payout row, then its split execution row, then the ledger accounts: always in that order.

This module talks to providers only through the PaymentProvider port; it never imports an adapter.
"""

import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import anyio
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.logging import get_logger
from app.db.base import utcnow
from app.models.beneficiary import Beneficiary
from app.models.payout import AttemptAction, AttemptOutcome, Payout, PayoutAttempt, PayoutStatus
from app.models.split import AllocationStatus, ExecutionStatus, SplitAllocation, SplitExecution
from app.models.user import User
from app.models.webhook_event import WebhookEventRecord
from app.providers.payments import PaymentProvider
from app.providers.types import (
    Money,
    ProviderError,
    TransferNotSent,
    TransferRequest,
    TransferResult,
    TransferStatus,
    WebhookEvent,
)
from app.schemas.common import format_kobo
from app.services import audit, ledger, notifications, webhook_events
from app.services.audit import SYSTEM_CONTEXT, RequestContext
from app.services.eligibility import blocker_for
from app.services.split_planner import overall_status

logger = get_logger(__name__)

MAX_SEND_ATTEMPTS = 3
# Wait before the 2nd and the 3rd send. Short, so a sandbox demo finishes in minutes.
RETRY_DELAYS = (timedelta(minutes=1), timedelta(minutes=3))
# How long a claimed payout is "ours" while we call the provider. If we crash, it becomes due
# again after this, and the next run checks its status (rule 1).
LEASE = timedelta(minutes=2)
# "The provider has no record of this reference" only counts once the send is this old:
# a transfer created a moment ago may not be searchable yet.
NOT_FOUND_GRACE = timedelta(minutes=5)
# After a timeout, check the status this soon.
UNCERTAIN_RECHECK = timedelta(minutes=1)
# While the provider says "pending", re-check after 2, 5, 15, 60 minutes, then every 6 hours.
# The webhook normally arrives first; these checks are the safety net, kept sparse because
# every check is one request through the proxy (free plan: 500 a month).
CHECK_DELAYS = (timedelta(minutes=2), timedelta(minutes=5), timedelta(minutes=15), timedelta(hours=1))
MAX_CHECK_DELAY = timedelta(hours=6)
WORKER_BATCH = 20

# TransferNotSent codes meaning "the request never reached the provider".
_NEVER_REACHED = {"proxy_not_configured", "proxy_or_network_unreachable", "provider_not_configured"}

ProviderFor = Callable[[str], PaymentProvider]  # country code -> payment provider (the region router)


# ---------------------------------------------------------------------------
# Creating a payout (called by the split engine, inside its transaction)
# ---------------------------------------------------------------------------


def create_for_allocation(db: Session, *, allocation: SplitAllocation, beneficiary: Beneficiary) -> Payout:
    """The transfer instruction for one beneficiary allocation. Due immediately. The caller commits."""
    assert allocation.payout_reference is not None  # noqa: S101 - set by the engine
    assert beneficiary.account_name is not None  # noqa: S101 - only verified beneficiaries get allocations
    payout = Payout(
        id=uuid.uuid4(),
        user_id=allocation.user_id,
        split_allocation_id=allocation.id,
        split_execution_id=allocation.execution_id,
        beneficiary_id=beneficiary.id,
        amount_kobo=allocation.allocated_kobo,
        currency=beneficiary.currency,
        destination_name=allocation.destination_name,
        bank_code=beneficiary.bank_code,
        bank_name=beneficiary.bank_name,
        account_number=beneficiary.account_number,
        account_name=beneficiary.account_name,
        narration=(beneficiary.narration or f"PaySplit transfer: {beneficiary.name}")[:100],
        reference=allocation.payout_reference,
        current_reference=allocation.payout_reference,
        status=PayoutStatus.PENDING.value,
        attempt_count=0,
        max_attempts=MAX_SEND_ATTEMPTS,
        status_checks=0,
        next_action_at=utcnow(),
    )
    db.add(payout)
    return payout


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _lock_payout(db: Session, payout_id: uuid.UUID) -> Payout:
    payout = db.scalars(
        select(Payout).where(Payout.id == payout_id).with_for_update().execution_options(populate_existing=True)
    ).one()
    return payout


def _lock_execution(db: Session, execution_id: uuid.UUID) -> SplitExecution:
    return db.scalars(
        select(SplitExecution)
        .where(SplitExecution.id == execution_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one()


def _latest_send(db: Session, payout_id: uuid.UUID) -> PayoutAttempt | None:
    return db.scalars(
        select(PayoutAttempt)
        .where(PayoutAttempt.payout_id == payout_id, PayoutAttempt.action == AttemptAction.SEND.value)
        .order_by(PayoutAttempt.sequence.desc())
        .limit(1)
    ).one_or_none()


def _add_attempt(
    db: Session,
    payout: Payout,
    action: AttemptAction,
    reference: str,
    outcome: AttemptOutcome,
    *,
    source: str,
    attempt_number: int | None = None,
    provider_status: str | None = None,
    error_code: str | None = None,
    message: str | None = None,
    finished: bool = True,
) -> PayoutAttempt:
    sequence = (
        db.scalar(
            select(func.coalesce(func.max(PayoutAttempt.sequence), 0)).where(PayoutAttempt.payout_id == payout.id)
        )
        or 0
    ) + 1
    attempt = PayoutAttempt(
        id=uuid.uuid4(),
        payout_id=payout.id,
        sequence=sequence,
        action=action.value,
        attempt_number=attempt_number,
        reference=reference,
        outcome=outcome.value,
        provider_status=provider_status,
        error_code=error_code,
        message=(message or None) and message[:200],
        source=source,
        finished_at=utcnow() if finished else None,
    )
    db.add(attempt)
    db.flush()
    return attempt


def _check_delay(checks_so_far: int) -> timedelta:
    if checks_so_far < len(CHECK_DELAYS):
        return CHECK_DELAYS[checks_so_far]
    return MAX_CHECK_DELAY


def _audit(db: Session, ctx: RequestContext, action: str, payout: Payout, **details: Any) -> None:
    audit.record(
        db,
        ctx,
        action,
        actor_type="system",
        target_type="payout",
        target_id=payout.id,
        details={
            "status": payout.status,
            "amount_kobo": payout.amount_kobo,
            "attempt_count": payout.attempt_count,
            "split_execution_id": str(payout.split_execution_id),
            **details,
        },
    )


# ---------------------------------------------------------------------------
# Money follows the final status
# ---------------------------------------------------------------------------


def _refresh_execution(db: Session, execution: SplitExecution, now: datetime) -> None:
    """Recompute the split's FR-19 status from its allocations (Pending until every transfer is final)."""
    statuses = [
        AllocationStatus(status)
        for status in db.scalars(
            select(SplitAllocation.status).where(SplitAllocation.execution_id == execution.id)
        ).all()
    ]
    if not statuses:
        return
    new_status = overall_status(statuses)
    execution.status = new_status.value
    if new_status is not ExecutionStatus.PENDING and execution.completed_at is None:
        execution.completed_at = now


# --- Notifications (stage 11). Bank name + last 4 digits only, never the full account number,
# and never the provider's raw error text (it can contain anything).


def _where(payout: Payout) -> str:
    return f"{payout.destination_name} ({payout.bank_name}, account ending {payout.account_number[-4:]})"


def _notify_receipt(db: Session, payout: Payout, allocation: SplitAllocation, now: datetime) -> None:
    """FR-24 "receipt for each successful disbursement"."""
    amount = format_kobo(payout.amount_kobo, payout.currency)
    transaction_id = allocation.ledger_transaction_id
    when = now.astimezone(ZoneInfo(get_settings().timezone)).strftime("%d %b %Y, %H:%M")
    notifications.notify_safely(
        db,
        user_id=payout.user_id,
        kind="transfer_receipt",
        title=f"Receipt: {amount} sent to {payout.destination_name}",
        body="\n".join(
            [
                f"{amount} was sent to {_where(payout)} on {when} (Lagos time).",
                f"Account name: {payout.account_name}.",
                f"Reference: {payout.reference}.",
                f"Download the receipt: GET /v1/transactions/{transaction_id}/receipt.pdf",
            ]
        ),
        dedupe_key=f"payout:{payout.id}:success",
        data={
            "payout_id": str(payout.id),
            "transaction_id": str(transaction_id),
            "amount_kobo": payout.amount_kobo,
            "receipt_url": f"/v1/transactions/{transaction_id}/receipt.pdf",
        },
    )


def _notify_failed(db: Session, payout: Payout) -> None:
    """Scope "transfer failed" (mandatory: money the user meant to send didn't arrive)."""
    amount = format_kobo(payout.amount_kobo, payout.currency)
    tries = f"{payout.attempt_count} attempt{'s' if payout.attempt_count != 1 else ''}"
    notifications.notify_safely(
        db,
        user_id=payout.user_id,
        kind="transfer_failed",
        title=f"Transfer to {payout.destination_name} failed: money returned",
        body="\n".join(
            [
                f"We couldn't send {amount} to {_where(payout)} after {tries}.",
                "The money is back in your salary account: nothing was lost.",
                "Check the beneficiary's details, then use Run Now to send it again, or contact support.",
            ]
        ),
        dedupe_key=f"payout:{payout.id}:failed",
        data={"payout_id": str(payout.id), "amount_kobo": payout.amount_kobo, "attempts": payout.attempt_count},
    )


def _notify_retrying(db: Session, payout: Payout) -> None:
    """Scope "transfer retrying". Once per transfer (not once per retry), so a flaky bank can't spam."""
    amount = format_kobo(payout.amount_kobo, payout.currency)
    notifications.notify_safely(
        db,
        user_id=payout.user_id,
        kind="transfer_retrying",
        title=f"Transfer to {payout.destination_name} is being retried",
        body="\n".join(
            [
                f"The transfer of {amount} to {_where(payout)} didn't go through on the first try.",
                f"PaySplit will retry it automatically (up to {payout.max_attempts} attempts). The money stays set "
                "aside; you don't need to do anything. If every attempt fails, it goes back to your salary account.",
            ]
        ),
        dedupe_key=f"payout:{payout.id}:retrying",
        data={"payout_id": str(payout.id), "amount_kobo": payout.amount_kobo, "max_attempts": payout.max_attempts},
    )


def _finalize_success(db: Session, payout: Payout, fee_kobo: int, now: datetime) -> str:
    execution = _lock_execution(db, payout.split_execution_id)
    allocation = db.get(SplitAllocation, payout.split_allocation_id)
    assert allocation is not None  # noqa: S101
    try:
        posted = ledger.settle_payout(
            db,
            user_id=payout.user_id,
            amount_kobo=payout.amount_kobo,
            fee_kobo=fee_kobo,
            reference=f"payout:{payout.id}:settled",
            details={"payout_id": str(payout.id), "provider_transfer_id": payout.provider_transfer_id},
        )
    except ledger.InsufficientFunds:
        # The provider says the money left, but our books show less cash at the provider than that.
        # Never hide it: keep the payout open and flag it for an admin (Scope: surface mismatches).
        payout.needs_review_reason = "Provider confirmed the transfer but the ledger could not record the settlement"
        payout.next_action_at = now + MAX_CHECK_DELAY
        logger.error("payout_settlement_blocked", payout_id=str(payout.id))
        _audit(db, SYSTEM_CONTEXT, "payout.needs_review", payout, reason="settlement_blocked")
        return "needs_review"
    payout.status = PayoutStatus.SUCCESS.value
    payout.fee_kobo = fee_kobo
    payout.settlement_ledger_transaction_id = posted.transaction.id
    payout.completed_at = now
    payout.next_action_at = None
    payout.last_error_code = None
    allocation.status = AllocationStatus.SUCCESSFUL.value
    _refresh_execution(db, execution, now)
    _audit(db, SYSTEM_CONTEXT, "payout.succeeded", payout, fee_kobo=fee_kobo)
    _notify_receipt(db, payout, allocation, now)
    logger.info("payout_succeeded", payout_id=str(payout.id), attempts=payout.attempt_count)
    return "succeeded"


def _finalize_failed(db: Session, payout: Payout, now: datetime, code: str, reason: str | None) -> str:
    """Give up: reverse the set-aside money back to the salary account (a NEW ledger entry)."""
    execution = _lock_execution(db, payout.split_execution_id)
    allocation = db.get(SplitAllocation, payout.split_allocation_id)
    assert allocation is not None and allocation.ledger_transaction_id is not None  # noqa: S101
    posted = ledger.reverse_transaction(
        db,
        original_id=allocation.ledger_transaction_id,
        reference=f"payout:{payout.id}:reversed",
        description=f"Transfer to {payout.destination_name} failed: returned to salary account",
        details={"payout_id": str(payout.id), "reason_code": code},
    )
    payout.status = PayoutStatus.FAILED.value
    payout.reversal_ledger_transaction_id = posted.transaction.id
    payout.completed_at = now
    payout.next_action_at = None
    payout.last_error_code = code
    payout.failure_reason = (reason or payout.failure_reason or code)[:200]
    # FR-19 "never partial": a failed allocation moved nothing, so its amount is 0 and the
    # split's beneficiary total goes down by the same amount (the money is back in the salary account).
    allocation.status = AllocationStatus.FAILED.value
    allocation.allocated_kobo = 0
    execution.allocated_to_beneficiaries_kobo -= payout.amount_kobo
    _refresh_execution(db, execution, now)
    _audit(db, SYSTEM_CONTEXT, "payout.failed", payout, reason_code=code)
    _notify_failed(db, payout)
    logger.warning("payout_failed", payout_id=str(payout.id), reason_code=code, attempts=payout.attempt_count)
    return "failed"


def _after_failed_attempt(db: Session, payout: Payout, now: datetime, code: str, reason: str | None) -> str:
    """One attempt definitely failed: schedule the next one, or give up after the last."""
    payout.last_error_code = code
    if reason:
        payout.failure_reason = reason[:200]
    if payout.attempt_count >= payout.max_attempts:
        return _finalize_failed(db, payout, now, code, reason)
    payout.status = PayoutStatus.RETRYING.value
    payout.next_action_at = now + RETRY_DELAYS[min(payout.attempt_count - 1, len(RETRY_DELAYS) - 1)]
    _audit(db, SYSTEM_CONTEXT, "payout.retry_scheduled", payout, reason_code=code)
    _notify_retrying(db, payout)
    return "retry_scheduled"


def _flag_conflict(db: Session, payout: Payout, result: TransferResult) -> str:
    payout.needs_review_reason = (
        f"Provider now reports {result.provider_status} for {result.reference}, but the payout is {payout.status}"
    )[:200]
    logger.error("payout_status_conflict", payout_id=str(payout.id), payout_status=payout.status)
    _audit(db, SYSTEM_CONTEXT, "payout.needs_review", payout, provider_status=result.provider_status)
    return "conflict_needs_review"


def _apply_result(db: Session, payout: Payout, send: PayoutAttempt, result: TransferResult, now: datetime) -> str:
    """Apply the provider's answer about one send. Never moves a final status backwards."""
    send.provider_status = result.provider_status[:30]
    contradicts = (result.status is TransferStatus.SUCCESS and send.outcome == AttemptOutcome.FAILED.value) or (
        result.status is TransferStatus.FAILED and send.outcome == AttemptOutcome.SUCCEEDED.value
    )
    if PayoutStatus(payout.status).is_final or contradicts:
        agrees = (payout.status == PayoutStatus.SUCCESS.value and result.status is not TransferStatus.FAILED) or (
            payout.status == PayoutStatus.FAILED.value and result.status is not TransferStatus.SUCCESS
        )
        if agrees and not contradicts:
            return "already_final"
        if result.status is TransferStatus.PENDING:
            return "already_final"
        return _flag_conflict(db, payout, result)

    is_current = send.id == (latest.id if (latest := _latest_send(db, payout.id)) else None)
    if result.provider_transfer_id and is_current:
        payout.provider_transfer_id = result.provider_transfer_id[:60]

    if result.status is TransferStatus.SUCCESS:
        send.outcome = AttemptOutcome.SUCCEEDED.value
        if not is_current:
            # An OLDER reference succeeded while a newer attempt exists: should be impossible
            # (we only retry after a confirmed failure). Never pay attention silently.
            return _flag_conflict(db, payout, result)
        return _finalize_success(db, payout, result.fee_kobo or 0, now)

    if result.status is TransferStatus.FAILED:
        already_known = send.outcome == AttemptOutcome.FAILED.value
        send.outcome = AttemptOutcome.FAILED.value
        if result.failure_reason:
            send.message = result.failure_reason[:200]
        if not is_current or already_known:
            return "unchanged"
        return _after_failed_attempt(db, payout, now, "transfer_failed", result.failure_reason)

    # Still pending at the provider: check again later (the webhook usually comes first).
    if is_current:
        send.outcome = AttemptOutcome.ACCEPTED.value
        payout.next_action_at = now + _check_delay(payout.status_checks)
    return "pending"


# ---------------------------------------------------------------------------
# The worker: claim due payouts, call the provider outside any transaction, record the answer
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Job:
    payout_id: uuid.UUID
    action: AttemptAction
    attempt_id: uuid.UUID  # send: the new in-flight attempt; check: the send being checked
    reference: str
    country: str
    request: TransferRequest | None = None


@dataclass
class WorkerReport:
    claimed: int = 0
    outcomes: Counter[str] = field(default_factory=Counter)

    def as_dict(self) -> dict[str, Any]:
        return {"claimed": self.claimed, "outcomes": dict(self.outcomes)}


def _send_blocker(db: Session, payout: Payout, user: User) -> tuple[str, str] | None:
    """Re-checked before EVERY send, because time passes between the split and the transfer."""
    if blocker_for(user) is not None:
        return "user_not_eligible", "The account is no longer allowed to make transfers (verification)"
    beneficiary = db.get(Beneficiary, payout.beneficiary_id)
    if beneficiary is None or beneficiary.is_deleted:
        return "beneficiary_deleted", "The beneficiary was deleted before the transfer was sent"
    return None


def _next_job(db: Session, payout: Payout, now: datetime) -> Job | None:
    user = db.get(User, payout.user_id)
    assert user is not None  # noqa: S101
    country = user.country or "NG"
    latest = _latest_send(db, payout.id)

    resendable = (AttemptOutcome.FAILED.value, AttemptOutcome.NOT_SENT.value, AttemptOutcome.NOT_RECEIVED.value)
    if latest is not None and latest.outcome not in resendable:
        # In flight (lease expired), uncertain, or accepted: ASK before doing anything else (rule 2).
        payout.next_action_at = now + LEASE
        return Job(payout.id, AttemptAction.STATUS_CHECK, latest.id, latest.reference, country)

    blocker = _send_blocker(db, payout, user)
    if blocker is not None:
        _finalize_failed(db, payout, now, *blocker)
        return None
    if payout.attempt_count >= payout.max_attempts:
        _finalize_failed(db, payout, now, payout.last_error_code or "attempts_exhausted", payout.failure_reason)
        return None

    number = payout.attempt_count + 1
    if latest is None:
        reference = payout.reference
    elif latest.outcome == AttemptOutcome.NOT_RECEIVED.value:
        reference = latest.reference  # unsure whether the provider has it: same reference (rule 3)
    else:
        reference = f"{payout.reference}_r{number}"  # sure the old one won't pay: a fresh reference
    attempt = _add_attempt(
        db,
        payout,
        AttemptAction.SEND,
        reference,
        AttemptOutcome.IN_FLIGHT,
        source="worker",
        attempt_number=number,
        finished=False,
    )
    payout.attempt_count = number
    payout.current_reference = reference
    payout.status_checks = 0
    payout.next_action_at = now + LEASE
    request = TransferRequest(
        reference=reference,
        bank_code=payout.bank_code,
        account_number=payout.account_number,
        account_name=payout.account_name,
        amount=Money(payout.amount_kobo, payout.currency),
        narration=payout.narration,
    )
    return Job(payout.id, AttemptAction.SEND, attempt.id, reference, country, request)


def claim_due(db: Session, *, limit: int = WORKER_BATCH, payout_id: uuid.UUID | None = None) -> list[Job]:
    """Pick due payouts and write down what we are about to do (committed BEFORE any provider call)."""
    now = utcnow()
    query = select(Payout).where(Payout.next_action_at.is_not(None), Payout.next_action_at <= now)
    if payout_id is not None:
        query = query.where(Payout.id == payout_id)
    rows = db.scalars(query.order_by(Payout.next_action_at).limit(limit).with_for_update(skip_locked=True)).all()
    jobs = [job for payout in rows if (job := _next_job(db, payout, now)) is not None]
    db.commit()
    return jobs


@dataclass(frozen=True)
class CallOutcome:
    kind: str  # result, not_found, not_sent, uncertain, check_failed
    result: TransferResult | None = None
    code: str | None = None
    message: str | None = None


async def _call_provider(provider: PaymentProvider, job: Job) -> CallOutcome:
    if job.action is AttemptAction.SEND:
        assert job.request is not None  # noqa: S101
        try:
            return CallOutcome("result", await provider.transfer(job.request))
        except TransferNotSent as exc:
            return CallOutcome("not_sent", code=exc.code, message=str(exc))
        except ProviderError as exc:
            return CallOutcome("uncertain", code="provider_no_answer", message=str(exc))
        except Exception:  # noqa: BLE001 - after a possible send, anything unexpected means "unsure", never "failed"
            logger.exception("payout_send_unexpected_error", payout_id=str(job.payout_id))
            return CallOutcome("uncertain", code="unexpected_error", message="Unexpected error while sending")
    try:
        result = await provider.verify_transfer(job.reference)
    except TransferNotSent as exc:
        return CallOutcome("check_failed", code=exc.code, message=str(exc))
    except ProviderError as exc:
        return CallOutcome("check_failed", code="provider_no_answer", message=str(exc))
    return CallOutcome("result", result) if result is not None else CallOutcome("not_found")


def record_outcome(db: Session, job: Job, provider_name: str, outcome: CallOutcome, *, source: str = "worker") -> str:
    """Save what the provider said, in one transaction. Returns a short outcome word."""
    now = utcnow()
    payout = _lock_payout(db, job.payout_id)
    payout.provider = payout.provider or provider_name
    send = db.get(PayoutAttempt, job.attempt_id)
    assert send is not None  # noqa: S101
    word = (
        _record_send(db, payout, send, outcome, now)
        if job.action is AttemptAction.SEND
        else _record_check(db, payout, send, outcome, now, source)
    )
    db.commit()
    return word


def _record_send(db: Session, payout: Payout, send: PayoutAttempt, outcome: CallOutcome, now: datetime) -> str:
    send.finished_at = now
    _audit(db, SYSTEM_CONTEXT, "payout.sent", payout, attempt_number=send.attempt_number, call_outcome=outcome.kind)
    if outcome.kind == "result":
        assert outcome.result is not None  # noqa: S101
        send.outcome = AttemptOutcome.ACCEPTED.value
        return _apply_result(db, payout, send, outcome.result, now)
    send.error_code, send.message = outcome.code, (outcome.message or "")[:200] or None
    if outcome.kind == "not_sent":
        # Certainly not created at the provider: counts as a failed attempt (safe to retry).
        send.outcome = AttemptOutcome.NOT_SENT.value if outcome.code in _NEVER_REACHED else AttemptOutcome.FAILED.value
        if outcome.code == "proxy_not_configured":
            logger.error("payout_proxy_not_configured", payout_id=str(payout.id))
        if PayoutStatus(payout.status).is_final:
            return "already_final"
        return _after_failed_attempt(db, payout, now, outcome.code or "not_sent", outcome.message)
    # Uncertain: the transfer may exist. Check its status soon; never resend blindly.
    send.outcome = AttemptOutcome.UNCERTAIN.value
    payout.last_error_code = outcome.code
    if not PayoutStatus(payout.status).is_final:
        payout.next_action_at = now + UNCERTAIN_RECHECK
    return "uncertain"


def _record_check(
    db: Session, payout: Payout, send: PayoutAttempt, outcome: CallOutcome, now: datetime, source: str
) -> str:
    result = outcome.result
    check_outcome = {
        "not_found": AttemptOutcome.NOT_FOUND,
        "check_failed": AttemptOutcome.CHECK_FAILED,
    }.get(outcome.kind)
    if result is not None:
        check_outcome = {
            TransferStatus.SUCCESS: AttemptOutcome.SUCCEEDED,
            TransferStatus.FAILED: AttemptOutcome.FAILED,
        }.get(result.status, AttemptOutcome.PENDING)
    assert check_outcome is not None  # noqa: S101
    _add_attempt(
        db,
        payout,
        AttemptAction.STATUS_CHECK,
        send.reference,
        check_outcome,
        source=source,
        provider_status=result.provider_status[:30] if result else None,
        error_code=outcome.code,
        message=outcome.message,
    )
    if result is not None:
        word = _apply_result(db, payout, send, result, now)
        if word == "pending":
            payout.status_checks += 1
        return word
    if PayoutStatus(payout.status).is_final:
        return "already_final"
    if outcome.kind == "check_failed":
        payout.last_error_code = outcome.code
        payout.next_action_at = now + _check_delay(payout.status_checks)
        payout.status_checks += 1
        return "check_failed"
    # Not found. Only believe it once the send is old enough to be searchable at the provider.
    if send.created_at > now - NOT_FOUND_GRACE:
        payout.next_action_at = (send.created_at + NOT_FOUND_GRACE) if send.created_at else now + UNCERTAIN_RECHECK
        return "not_found_yet"
    send.outcome = AttemptOutcome.NOT_RECEIVED.value
    payout.next_action_at = now  # resend with the SAME reference on the next run (rule 3)
    if payout.attempt_count >= payout.max_attempts:
        return _finalize_failed(db, payout, now, "not_received_by_provider", "The provider never received the transfer")
    return "resend_scheduled"


async def process_due(
    db: Session,
    provider_for: ProviderFor,
    *,
    limit: int = WORKER_BATCH,
    payout_id: uuid.UUID | None = None,
    source: str = "worker",
) -> WorkerReport:
    """Run the worker once: send what's due, check what's uncertain, record every answer."""
    jobs = await anyio.to_thread.run_sync(lambda: claim_due(db, limit=limit, payout_id=payout_id))
    report = WorkerReport(claimed=len(jobs))
    for job in jobs:
        provider = provider_for(job.country)
        outcome = await _call_provider(provider, job)
        word = await anyio.to_thread.run_sync(
            lambda job=job, outcome=outcome, name=provider.name: record_outcome(db, job, name, outcome, source=source)
        )
        report.outcomes[word] += 1
    if jobs:
        logger.info("payout_worker_ran", **report.as_dict())
    return report


async def process_due_in_background(provider_for: ProviderFor) -> None:
    """Started after a split commits (Run Now, salary pay-in) so transfers go out within seconds.
    Uses its own database session: the request's session is closed by then."""
    from app.db.session import get_sessionmaker

    db = get_sessionmaker()()
    try:
        await process_due(db, provider_for)
    except Exception:  # noqa: BLE001 - logged; the scheduler / admin run picks the payouts up later
        db.rollback()
        logger.exception("payout_worker_failed")
    finally:
        db.close()


def make_due_now(db: Session, payout_id: uuid.UUID) -> Payout:
    """Admin "check / retry now": pull a non-final payout's next action forward. The caller commits."""
    payout = _lock_payout(db, payout_id)
    if not PayoutStatus(payout.status).is_final:
        payout.next_action_at = utcnow()
    return payout


# ---------------------------------------------------------------------------
# Transfer webhooks (Flutterwave transfer.completed)
# ---------------------------------------------------------------------------


class TransferCheckUnavailable(Exception):  # noqa: N818
    """We couldn't confirm a transfer webhook with the provider: answer 503 so it is sent again."""


def _find_send(db: Session, provider_name: str, reference: str) -> tuple[uuid.UUID, uuid.UUID] | None:
    row = db.execute(
        select(PayoutAttempt.payout_id, PayoutAttempt.id)
        .join(Payout, Payout.id == PayoutAttempt.payout_id)
        .where(
            PayoutAttempt.reference == reference,
            PayoutAttempt.action == AttemptAction.SEND.value,
            (Payout.provider == provider_name) | Payout.provider.is_(None),
        )
        .order_by(PayoutAttempt.sequence.desc())
        .limit(1)
    ).first()
    db.rollback()
    return (row[0], row[1]) if row else None


def _already_recorded(db: Session, event: WebhookEvent) -> bool:
    found = db.scalar(
        select(WebhookEventRecord.id).where(
            WebhookEventRecord.provider == event.provider, WebhookEventRecord.dedupe_key == event.dedupe_key[:200]
        )
    )
    db.rollback()
    return found is not None


def _apply_webhook(
    db: Session,
    event: WebhookEvent,
    found: tuple[uuid.UUID, uuid.UUID],
    provider_name: str,
    result: TransferResult | None,
) -> str:
    record_id = webhook_events.claim(db, event)
    if record_id is None:
        db.rollback()
        return "duplicate"
    payout_id, attempt_id = found
    job = Job(payout_id, AttemptAction.STATUS_CHECK, attempt_id, event.data["reference"], "NG")
    outcome = CallOutcome("result", result) if result is not None else CallOutcome("not_found")
    now = utcnow()
    payout = _lock_payout(db, payout_id)
    payout.provider = payout.provider or provider_name
    send = db.get(PayoutAttempt, job.attempt_id)
    assert send is not None  # noqa: S101
    word = _record_check(db, payout, send, outcome, now, source="webhook")
    webhook_events.finish(db, record_id, word, "payout", payout_id)
    db.commit()
    return word


async def handle_transfer_webhook(db: Session, provider: PaymentProvider, event: WebhookEvent) -> str:
    """A transfer webhook is a HINT: the body is never trusted, Flutterwave is asked directly."""
    reference = event.data.get("reference")
    if not reference:
        return await anyio.to_thread.run_sync(webhook_events.record_unmatched, db, event, "unmatched_no_reference")
    found = await anyio.to_thread.run_sync(_find_send, db, provider.name, str(reference))
    if found is None:
        # Signed by the provider but not one of our transfers (e.g. one made in the dashboard).
        return await anyio.to_thread.run_sync(webhook_events.record_unmatched, db, event, "unmatched")
    if await anyio.to_thread.run_sync(_already_recorded, db, event):
        return "duplicate"  # answered without spending a proxy request
    try:
        result = await provider.verify_transfer(str(reference))
    except ProviderError as exc:
        logger.warning("transfer_webhook_verify_failed", reason=str(exc))
        raise TransferCheckUnavailable(str(exc)) from None
    return await anyio.to_thread.run_sync(_apply_webhook, db, event, found, provider.name, result)


# ---------------------------------------------------------------------------
# Reading (FR-20, FR-23, FR-31)
# ---------------------------------------------------------------------------


def get_payout(db: Session, payout_id: uuid.UUID, *, user_id: uuid.UUID | None) -> Payout:
    """user_id=None is the admin view. Someone else's payout answers 404, not 403."""
    payout = db.get(Payout, payout_id)
    if payout is None or (user_id is not None and payout.user_id != user_id):
        raise AppError("not_found", "Payout not found.", status_code=404)
    return payout


def attempts_of(db: Session, payout_id: uuid.UUID) -> list[PayoutAttempt]:
    return list(
        db.scalars(
            select(PayoutAttempt).where(PayoutAttempt.payout_id == payout_id).order_by(PayoutAttempt.sequence)
        ).all()
    )


def payouts_by_allocation(db: Session, allocation_ids: list[uuid.UUID]) -> dict[uuid.UUID, Payout]:
    if not allocation_ids:
        return {}
    rows = db.scalars(select(Payout).where(Payout.split_allocation_id.in_(allocation_ids))).all()
    return {row.split_allocation_id: row for row in rows}


def list_payouts(
    db: Session,
    *,
    user_id: uuid.UUID | None,
    status: PayoutStatus | None = None,
    beneficiary_id: uuid.UUID | None = None,
    split_execution_id: uuid.UUID | None = None,
    needs_review: bool | None = None,
    limit: int,
    offset: int,
) -> tuple[list[Payout], int]:
    filters: list[Any] = []
    if user_id is not None:
        filters.append(Payout.user_id == user_id)
    if status is not None:
        filters.append(Payout.status == status.value)
    if beneficiary_id is not None:
        filters.append(Payout.beneficiary_id == beneficiary_id)
    if split_execution_id is not None:
        filters.append(Payout.split_execution_id == split_execution_id)
    if needs_review is not None:
        filters.append(
            Payout.needs_review_reason.is_not(None) if needs_review else Payout.needs_review_reason.is_(None)
        )
    total = db.scalar(select(func.count()).select_from(Payout).where(*filters)) or 0
    rows = db.scalars(
        select(Payout).where(*filters).order_by(Payout.created_at.desc(), Payout.id).limit(limit).offset(offset)
    ).all()
    return list(rows), int(total)
