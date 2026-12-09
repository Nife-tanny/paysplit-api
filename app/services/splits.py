"""The split engine (FR-18 to FR-20) and the wallet -> salary move (FR-11), stage 6.

How a run is made safe:
- Everything for one user runs under a lock on the user's row (SELECT ... FOR UPDATE).
  Two runs for the same user (two webhook copies, a webhook + Run Now, two Run Now
  clicks) queue up; the second one sees what the first did. Rule edits take the same
  lock, so rules can't change in the middle of a run.
- One run is ONE database transaction: the execution, every allocation and every ledger
  posting are committed together or not at all. A crash halfway leaves nothing behind.
- UNIQUE (salary_payment_id) on split_executions: a salary payment is split once.
- UNIQUE (user_id, idempotency_key): a Run Now request is executed once.
- Every allocation posts to the ledger with the reference "split:<execution>:<rule>".

Which funds a run may use:
- Automatic: the confirmed salary payment's amount (percentages are calculated from it),
  limited to what is really in the salary account.
- Run Now: the salary balance MINUS money earmarked elsewhere: payments still waiting for
  their own automatic split, and payments held for review because they were over the
  pay-in limit. So Run Now can never take money a salary payment's own split needs
  ("must not allocate the same funds more than once"; "must not split the same salary
  payment again").

Beneficiary allocations are set aside in the ledger (payouts_in_transit) and stay
`pending` until their payout (services/payouts.py, stage 7) is confirmed, or fails and the
money returns. The payout row is created in the same transaction as the split.
"""

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.core.logging import get_logger
from app.db.base import utcnow
from app.models.beneficiary import Beneficiary
from app.models.salary import PaymentStatus, SalaryPayment
from app.models.split import (
    AllocationStatus,
    ExecutionStatus,
    ExecutionTrigger,
    SkipReason,
    SplitAllocation,
    SplitExecution,
)
from app.models.split_rule import AllocationType, DestinationType
from app.models.user import User
from app.models.wallet import Wallet
from app.schemas.common import format_kobo
from app.services import audit, ledger, limits, notifications, payouts, split_rules
from app.services.audit import SYSTEM_CONTEXT, RequestContext
from app.services.eligibility import RestrictedAction, blocker_for, ensure_allowed
from app.services.split_planner import Plan, RuleInput, TransferAllowance, plan

logger = get_logger(__name__)

HOLD_OVER_LIMIT = "over_payin_limit"
NOTE_NO_ACTIVE_RULES = "no_active_rules"
NOTE_NOT_ELIGIBLE = "user_not_eligible"
PAYOUT_REFERENCE_PREFIX = "psout_"


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------


def _lock_user(db: Session, user_id: uuid.UUID) -> User:
    user = db.scalars(
        select(User).where(User.id == user_id).with_for_update().execution_options(populate_existing=True)
    ).one_or_none()
    if user is None:
        raise AppError("not_found", "User not found.", status_code=404)
    return user


def rule_inputs(db: Session, user_id: uuid.UUID) -> list[RuleInput]:
    """The user's active rules in execution order, with each destination's current state."""
    inputs: list[RuleInput] = []
    for rule in split_rules.active_rules_in_order(db, user_id):
        destination: Wallet | Beneficiary | None
        if rule.destination_type == DestinationType.WALLET.value:
            destination = db.get(Wallet, rule.wallet_id)
            ready = destination is not None and not destination.is_deleted
        else:
            destination = db.get(Beneficiary, rule.beneficiary_id)
            ready = destination is not None and not destination.is_deleted and destination.is_name_verified
        assert destination is not None  # noqa: S101 - foreign keys guarantee it
        inputs.append(
            RuleInput(
                rule_id=rule.id,
                priority=rule.priority,
                destination_type=DestinationType(rule.destination_type),
                destination_id=destination.id,
                destination_name=destination.name,
                allocation_type=AllocationType(rule.allocation_type),
                fixed_amount_kobo=rule.fixed_amount_kobo,
                percentage_bps=rule.percentage_bps,
                destination_ready=ready,
            )
        )
    return inputs


def transfer_allowance(db: Session, user: User) -> TransferAllowance:
    """Tier limits minus beneficiary money already set aside today (Lagos day)."""
    tier = limits.limits_for(user)
    since = limits.lagos_day_start(utcnow())
    used_today = db.scalar(
        select(func.coalesce(func.sum(SplitAllocation.allocated_kobo), 0)).where(
            SplitAllocation.user_id == user.id,
            SplitAllocation.destination_type == DestinationType.BENEFICIARY.value,
            SplitAllocation.status.in_([AllocationStatus.PENDING.value, AllocationStatus.SUCCESSFUL.value]),
            SplitAllocation.created_at >= since,
        )
    )
    return TransferAllowance(
        single_max_kobo=tier.single_transfer_max_kobo,
        remaining_today_kobo=max(0, tier.daily_transfer_max_kobo - int(used_today or 0)),
    )


def earmarked_kobo(db: Session, user_id: uuid.UUID, *, exclude_payment_id: uuid.UUID | None = None) -> int:
    """Salary that Run Now (or another payment's split) must not touch: confirmed payments
    still waiting for their automatic split, and payments held because they were over the limit."""
    has_split = exists().where(SplitExecution.salary_payment_id == SalaryPayment.id)
    filters: list[Any] = [
        SalaryPayment.user_id == user_id,
        SalaryPayment.status == PaymentStatus.CONFIRMED.value,
        or_(
            SalaryPayment.hold_reason == HOLD_OVER_LIMIT,
            and_(SalaryPayment.split_eligible.is_(True), ~has_split),
        ),
    ]
    if exclude_payment_id is not None:
        filters.append(SalaryPayment.id != exclude_payment_id)
    return int(db.scalar(select(func.coalesce(func.sum(SalaryPayment.amount_kobo), 0)).where(*filters)) or 0)


def salary_balance(db: Session, user_id: uuid.UUID) -> int:
    return ledger.balance(db, ledger.get_salary_account(db, user_id).id)


def run_now_available(db: Session, user_id: uuid.UUID) -> int:
    return max(0, salary_balance(db, user_id) - earmarked_kobo(db, user_id))


# ---------------------------------------------------------------------------
# Recording a run
# ---------------------------------------------------------------------------


def _record(
    db: Session,
    *,
    user_id: uuid.UUID,
    trigger: ExecutionTrigger,
    result: Plan,
    salary_payment_id: uuid.UUID | None = None,
    note: str | None = None,
    idempotency_key: str | None = None,
    request_fingerprint: str | None = None,
) -> SplitExecution:
    """Write the execution, its allocations and their ledger postings. The caller commits."""
    status = result.status
    execution = SplitExecution(
        id=uuid.uuid4(),
        user_id=user_id,
        trigger=trigger.value,
        status=status.value,
        salary_payment_id=salary_payment_id,
        base_amount_kobo=result.base_kobo,
        available_kobo=result.available_kobo,
        allocated_to_wallets_kobo=result.to_wallets_kobo,
        allocated_to_beneficiaries_kobo=result.to_beneficiaries_kobo,
        note=note,
        idempotency_key=idempotency_key,
        request_fingerprint=request_fingerprint,
        completed_at=None if status is ExecutionStatus.PENDING else utcnow(),
    )
    db.add(execution)
    db.flush()  # the UNIQUE checks fire here, before any money moves

    for planned in result.allocations:
        rule = planned.rule
        allocation = SplitAllocation(
            id=uuid.uuid4(),
            execution_id=execution.id,
            user_id=user_id,
            split_rule_id=rule.rule_id,
            position=planned.position,
            destination_type=rule.destination_type.value,
            wallet_id=rule.destination_id if rule.destination_type is DestinationType.WALLET else None,
            beneficiary_id=rule.destination_id if rule.destination_type is DestinationType.BENEFICIARY else None,
            destination_name=rule.destination_name,
            allocation_type=rule.allocation_type.value,
            fixed_amount_kobo=rule.fixed_amount_kobo,
            percentage_bps=rule.percentage_bps,
            priority=rule.priority,
            requested_kobo=planned.requested_kobo,
            allocated_kobo=planned.allocated_kobo,
            available_before_kobo=planned.available_before_kobo,
            status=planned.status.value,
            skip_reason=planned.skip_reason.value if planned.skip_reason else None,
        )
        if planned.allocated_kobo > 0:
            reference = f"split:{execution.id}:{rule.rule_id}"
            details = {"split_execution_id": str(execution.id), "split_rule_id": str(rule.rule_id)}
            if rule.destination_type is DestinationType.WALLET:
                wallet = db.get(Wallet, rule.destination_id)
                assert wallet is not None  # noqa: S101
                posted = ledger.allocate_to_wallet(
                    db, wallet=wallet, amount_kobo=planned.allocated_kobo, reference=reference, details=details
                )
            else:
                allocation.payout_reference = f"{PAYOUT_REFERENCE_PREFIX}{allocation.id.hex}"
                posted = ledger.reserve_for_payout(
                    db,
                    user_id=user_id,
                    amount_kobo=planned.allocated_kobo,
                    reference=reference,
                    description=f"Set aside for transfer to {rule.destination_name}",
                    details={**details, "beneficiary_id": str(rule.destination_id)},
                )
            allocation.ledger_transaction_id = posted.transaction.id
        db.add(allocation)
        if allocation.payout_reference is not None:
            # The transfer instruction is saved in the SAME transaction as the money set aside:
            # there can never be reserved money without a payout that will send or return it.
            db.flush()
            beneficiary = db.get(Beneficiary, rule.destination_id)
            assert beneficiary is not None  # noqa: S101
            payouts.create_for_allocation(db, allocation=allocation, beneficiary=beneficiary)
    db.flush()
    return execution


def _audit_run(db: Session, ctx: RequestContext, execution: SplitExecution, actor_type: str) -> None:
    audit.record(
        db,
        ctx,
        "split.executed",
        actor_type=actor_type,
        actor_id=execution.user_id if actor_type == "user" else None,
        target_type="split_execution",
        target_id=execution.id,
        details={
            "trigger": execution.trigger,
            "status": execution.status,
            "available_kobo": execution.available_kobo,
            "to_wallets_kobo": execution.allocated_to_wallets_kobo,
            "to_beneficiaries_kobo": execution.allocated_to_beneficiaries_kobo,
        },
    )


_RUN_TITLES: dict[str, str] = {
    ExecutionStatus.SUCCESSFUL.value: "Your salary was split",
    ExecutionStatus.PENDING.value: "Your salary was split: transfers on the way",
    ExecutionStatus.PARTIALLY_COMPLETED.value: "Your split ran partly",
    ExecutionStatus.FAILED.value: "Your split couldn't run",
}
_SKIP_WORDS: dict[str, str] = {
    SkipReason.INSUFFICIENT_FUNDS.value: "not enough money left",
    SkipReason.AMOUNT_TOO_SMALL.value: "the percentage rounds down to nothing",
    SkipReason.TRANSFER_LIMIT.value: "it would go over your transfer limit",
    SkipReason.DESTINATION_UNAVAILABLE.value: "the wallet or beneficiary is no longer available",
}


def _notify_run(db: Session, execution: SplitExecution, result: Plan) -> None:
    """FR-24 / Scope: "split executed (full or partial)" and "insufficient funds". Written in the
    split's own transaction, once per execution. Names are the user's own labels ("Rent", "Mum")."""
    currency = "NGN"
    money = lambda kobo: format_kobo(kobo, currency)  # noqa: E731
    run = "Run Now" if execution.trigger == ExecutionTrigger.RUN_NOW.value else "Automatic split"
    lines = [f"{run} of {money(result.available_kobo)}:"]
    if execution.note == NOTE_NOT_ELIGIBLE:
        lines.append("Your identity verification is no longer approved, so nothing was moved.")
    elif not result.allocations:
        lines.append("You have no active split rules, so everything stays in your salary account.")
    for planned in result.allocations:
        name = planned.rule.destination_name
        if planned.status is AllocationStatus.SKIPPED:
            reason = planned.skip_reason.value if planned.skip_reason else "skipped"
            words = _SKIP_WORDS.get(reason, reason.replace("_", " "))
            if planned.skip_reason is SkipReason.INSUFFICIENT_FUNDS:
                words += f"; needed {money(planned.requested_kobo)}, {money(planned.available_before_kobo)} was left"
            lines.append(f"- {name}: skipped ({words})")
        elif planned.rule.destination_type is DestinationType.WALLET:
            lines.append(f"- {name}: {money(planned.allocated_kobo)} moved to your wallet")
        else:
            lines.append(f"- {name}: {money(planned.allocated_kobo)} being sent (you'll get a receipt)")
    lines.append(f"Left in your salary account: {money(result.remaining_kobo)}.")
    notifications.notify_safely(
        db,
        user_id=execution.user_id,
        kind="split_executed",
        title=_RUN_TITLES.get(execution.status, "Your split ran"),
        body="\n".join(lines),
        dedupe_key=f"split:{execution.id}",
        data={
            "split_execution_id": str(execution.id),
            "status": execution.status,
            "trigger": execution.trigger,
            "to_wallets_kobo": result.to_wallets_kobo,
            "to_beneficiaries_kobo": result.to_beneficiaries_kobo,
            "remaining_kobo": result.remaining_kobo,
        },
    )
    short = [a for a in result.allocations if a.skip_reason is SkipReason.INSUFFICIENT_FUNDS]
    if short:
        notifications.notify_safely(
            db,
            user_id=execution.user_id,
            kind="insufficient_funds",
            title=f"Not enough money for {len(short)} rule{'s' if len(short) != 1 else ''}",
            body="\n".join(
                [
                    "A fixed amount is paid in full or skipped, never paid in part. These were skipped:",
                    *(
                        f"- {a.rule.destination_name}: needed {money(a.requested_kobo)}, "
                        f"{money(a.available_before_kobo)} was available"
                        for a in short
                    ),
                    "The money stays in your salary account. You can lower the amount, change the priority, "
                    "or use Run Now later when there is enough.",
                ]
            ),
            dedupe_key=f"split:{execution.id}:insufficient_funds",
            data={
                "split_execution_id": str(execution.id),
                "skipped": [
                    {
                        "split_rule_id": str(a.rule.rule_id),
                        "requested_kobo": a.requested_kobo,
                        "available_kobo": a.available_before_kobo,
                    }
                    for a in short
                ],
            },
        )


# ---------------------------------------------------------------------------
# Automatic split (FR-18): one per confirmed salary payment
# ---------------------------------------------------------------------------


def execution_for_payment(db: Session, payment_id: uuid.UUID) -> SplitExecution | None:
    return db.scalars(select(SplitExecution).where(SplitExecution.salary_payment_id == payment_id)).one_or_none()


def run_automatic(db: Session, payment_id: uuid.UUID) -> SplitExecution | None:
    """Split one confirmed salary payment. Safe to call any number of times: the first call
    splits, later calls return the same execution. Returns None if the payment isn't splittable
    (not confirmed, or held for review)."""
    payment = db.get(SalaryPayment, payment_id)
    if payment is None:
        return None
    _lock_user(db, payment.user_id)
    db.refresh(payment)
    if payment.status != PaymentStatus.CONFIRMED.value or not payment.split_eligible:
        db.rollback()
        return None
    existing = execution_for_payment(db, payment_id)
    if existing is not None:
        db.rollback()
        return existing

    user = db.get(User, payment.user_id)
    assert user is not None  # noqa: S101
    available = max(
        0,
        min(
            payment.amount_kobo,
            salary_balance(db, user.id) - earmarked_kobo(db, user.id, exclude_payment_id=payment.id),
        ),
    )
    allowance = transfer_allowance(db, user)
    if blocker_for(user) is not None:
        # Verification was withdrawn after the money was credited: record the run as failed, move nothing.
        result = plan([], base_kobo=payment.amount_kobo, available_kobo=available, transfers=allowance)
        execution = _record(
            db,
            user_id=user.id,
            trigger=ExecutionTrigger.AUTOMATIC,
            result=result,
            salary_payment_id=payment.id,
            note=NOTE_NOT_ELIGIBLE,
        )
        execution.status = ExecutionStatus.FAILED.value
    else:
        rules = rule_inputs(db, user.id)
        result = plan(rules, base_kobo=payment.amount_kobo, available_kobo=available, transfers=allowance)
        note = NOTE_NO_ACTIVE_RULES if not rules else None
        execution = _record(
            db,
            user_id=user.id,
            trigger=ExecutionTrigger.AUTOMATIC,
            result=result,
            salary_payment_id=payment.id,
            note=note,
        )
    _audit_run(db, SYSTEM_CONTEXT, execution, "system")
    _notify_run(db, execution, result)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()  # another process split this payment first
        return execution_for_payment(db, payment_id)
    logger.info("split_executed", trigger="automatic", status=execution.status, split_execution_id=str(execution.id))
    return execution


def run_automatic_safely(db: Session, payment_id: uuid.UUID | None) -> None:
    """Called right after a pay-in is credited. A failure here must not undo the credit: the
    money is safely in the salary account, and the run is retried by the next webhook copy,
    the next admin check, or the scheduler (stage 8)."""
    if payment_id is None:
        return
    try:
        run_automatic(db, payment_id)
    except Exception:  # noqa: BLE001 - logged, never swallowed silently
        db.rollback()
        logger.exception("split_automatic_failed", salary_payment_id=str(payment_id))


def payments_awaiting_split(
    db: Session, limit: int = 100, *, confirmed_before: datetime | None = None
) -> list[uuid.UUID]:
    """Confirmed, eligible payments with no split yet (for the stage 8 scheduler's missed-run check).
    `confirmed_before` skips payments confirmed a moment ago, whose own split is probably running."""
    has_split = exists().where(SplitExecution.salary_payment_id == SalaryPayment.id)
    filters = [
        SalaryPayment.status == PaymentStatus.CONFIRMED.value,
        SalaryPayment.split_eligible.is_(True),
        ~has_split,
    ]
    if confirmed_before is not None:
        filters.append(SalaryPayment.confirmed_at < confirmed_before)
    return list(
        db.scalars(select(SalaryPayment.id).where(*filters).order_by(SalaryPayment.confirmed_at).limit(limit)).all()
    )


# ---------------------------------------------------------------------------
# Run Now (FR-18 manual): preview first, then confirm with the preview's token
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RunNowPreview:
    plan: Plan
    token: str
    can_run: bool
    reason: str | None  # why it can't run: no_active_rules, no_funds_available, nothing_to_allocate


def _preview_token(result: Plan) -> str:
    """A fingerprint of exactly what would happen. Confirming with it guarantees the user
    gets what they reviewed: if funds or rules changed since, the token no longer matches."""
    content = {
        "available": result.available_kobo,
        "allocations": [
            [str(a.rule.rule_id), str(a.rule.destination_id), a.requested_kobo, a.status.value]
            for a in result.allocations
        ],
    }
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()[:32]


def _build_preview(db: Session, user: User) -> RunNowPreview:
    rules = rule_inputs(db, user.id)
    available = run_now_available(db, user.id)
    # Run Now has no single salary payment, so percentages apply to the funds being split.
    result = plan(rules, base_kobo=available, available_kobo=available, transfers=transfer_allowance(db, user))
    reason = None
    if not rules:
        reason = "no_active_rules"
    elif available == 0:
        reason = "no_funds_available"
    elif result.to_wallets_kobo + result.to_beneficiaries_kobo == 0:
        reason = "nothing_to_allocate"
    return RunNowPreview(plan=result, token=_preview_token(result), can_run=reason is None, reason=reason)


def preview_run_now(db: Session, user: User) -> RunNowPreview:
    ensure_allowed(user, RestrictedAction.RUN_SPLIT)
    return _build_preview(db, user)


REASON_MESSAGES = {
    "no_active_rules": "You have no active split rules. Activate a rule first.",
    "no_funds_available": "There is no unallocated salary to split right now.",
    "nothing_to_allocate": "None of your active rules can be funded from the money available.",
}


def run_now(
    db: Session, ctx: RequestContext, user_id: uuid.UUID, *, preview_token: str, idempotency_key: str
) -> tuple[SplitExecution, bool]:
    """Execute Run Now. Returns (execution, created). Same key + same token = the same execution."""
    user = _lock_user(db, user_id)

    earlier = db.scalars(
        select(SplitExecution).where(
            SplitExecution.user_id == user_id, SplitExecution.idempotency_key == idempotency_key
        )
    ).one_or_none()
    if earlier is not None:
        db.rollback()
        if earlier.request_fingerprint != preview_token:
            raise AppError(
                "idempotency_key_reused", "This Idempotency-Key was already used for a different request.", 409
            )
        return earlier, False

    ensure_allowed(user, RestrictedAction.RUN_SPLIT)
    preview = _build_preview(db, user)
    if not preview.can_run:
        assert preview.reason is not None  # noqa: S101
        raise AppError(preview.reason, REASON_MESSAGES[preview.reason], 409)
    if preview.token != preview_token:
        raise AppError(
            "preview_outdated",
            "Your rules or available funds changed since the preview. Review the new preview and confirm again.",
            409,
            {"preview_token": preview.token},
        )
    execution = _record(
        db,
        user_id=user_id,
        trigger=ExecutionTrigger.RUN_NOW,
        result=preview.plan,
        idempotency_key=idempotency_key,
        request_fingerprint=preview_token,
    )
    _audit_run(db, ctx, execution, "user")
    _notify_run(db, execution, preview.plan)
    db.commit()
    logger.info("split_executed", trigger="run_now", status=execution.status, split_execution_id=str(execution.id))
    return execution, True


# ---------------------------------------------------------------------------
# History (FR-20)
# ---------------------------------------------------------------------------


def get_execution(db: Session, execution_id: uuid.UUID, *, user_id: uuid.UUID | None) -> SplitExecution:
    """user_id=None is the admin view. A user asking for someone else's run gets 404, not 403."""
    execution = db.get(SplitExecution, execution_id)
    if execution is None or (user_id is not None and execution.user_id != user_id):
        raise AppError("not_found", "Split execution not found.", status_code=404)
    return execution


def allocations_of(db: Session, execution_id: uuid.UUID) -> list[SplitAllocation]:
    return list(
        db.scalars(
            select(SplitAllocation)
            .where(SplitAllocation.execution_id == execution_id)
            .order_by(SplitAllocation.position)
        ).all()
    )


def list_executions(
    db: Session,
    *,
    user_id: uuid.UUID | None,
    trigger: ExecutionTrigger | None,
    status: ExecutionStatus | None,
    salary_payment_id: uuid.UUID | None = None,
    limit: int,
    offset: int,
) -> tuple[list[SplitExecution], int]:
    filters: list[Any] = []
    if user_id is not None:
        filters.append(SplitExecution.user_id == user_id)
    if trigger is not None:
        filters.append(SplitExecution.trigger == trigger.value)
    if status is not None:
        filters.append(SplitExecution.status == status.value)
    if salary_payment_id is not None:
        filters.append(SplitExecution.salary_payment_id == salary_payment_id)
    total = db.scalar(select(func.count()).select_from(SplitExecution).where(*filters)) or 0
    rows = db.scalars(
        select(SplitExecution)
        .where(*filters)
        .order_by(SplitExecution.created_at.desc(), SplitExecution.id)
        .limit(limit)
        .offset(offset)
    ).all()
    return list(rows), int(total)


# ---------------------------------------------------------------------------
# FR-11: move money from a wallet back to the salary account (internal ledger move)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WalletMove:
    wallet: Wallet
    amount_kobo: int
    wallet_balance_after_kobo: int
    salary_balance_after_kobo: int
    ledger_transaction_id: uuid.UUID | None
    created: bool


def _own_wallet(db: Session, user_id: uuid.UUID, wallet_id: uuid.UUID) -> Wallet:
    wallet = db.get(Wallet, wallet_id)
    if wallet is None or wallet.user_id != user_id or wallet.is_deleted:
        raise AppError("not_found", "Wallet not found.", status_code=404)
    return wallet


def preview_wallet_move(db: Session, user: User, wallet_id: uuid.UUID, amount_kobo: int) -> WalletMove:
    ensure_allowed(user, RestrictedAction.MOVE_WALLET_TO_SALARY)
    wallet = _own_wallet(db, user.id, wallet_id)
    wallet_balance = ledger.balance(db, ledger.get_wallet_account(db, wallet.id).id)
    if amount_kobo > wallet_balance:
        raise AppError(
            "insufficient_funds",
            "The amount is more than this wallet's balance.",
            409,
            {"requested_kobo": amount_kobo, "available_kobo": wallet_balance},
        )
    return WalletMove(
        wallet=wallet,
        amount_kobo=amount_kobo,
        wallet_balance_after_kobo=wallet_balance - amount_kobo,
        salary_balance_after_kobo=salary_balance(db, user.id) + amount_kobo,
        ledger_transaction_id=None,
        created=False,
    )


def move_wallet_to_salary(
    db: Session, ctx: RequestContext, user_id: uuid.UUID, wallet_id: uuid.UUID, amount_kobo: int, idempotency_key: str
) -> WalletMove:
    """Idempotent by key: the ledger reference is built from it, so a retry can't move the money twice,
    and the same key with a different amount or wallet is refused (409 reference_conflict)."""
    user = _lock_user(db, user_id)
    ensure_allowed(user, RestrictedAction.MOVE_WALLET_TO_SALARY)
    wallet = _own_wallet(db, user_id, wallet_id)
    posted = ledger.move_wallet_to_salary(
        db,
        wallet=wallet,
        amount_kobo=amount_kobo,
        reference=f"wallet_move:{user_id}:{idempotency_key}",
        details={"idempotency_key": idempotency_key},
    )
    if posted.created:
        audit.record(
            db,
            ctx,
            "wallet.moved_to_salary",
            actor_type="user",
            actor_id=user_id,
            target_type="wallet",
            target_id=wallet.id,
            details={"amount_kobo": amount_kobo, "ledger_transaction_id": str(posted.transaction.id)},
        )
    db.commit()
    return WalletMove(
        wallet=wallet,
        amount_kobo=amount_kobo,
        wallet_balance_after_kobo=ledger.balance(db, ledger.get_wallet_account(db, wallet.id).id),
        salary_balance_after_kobo=salary_balance(db, user_id),
        ledger_transaction_id=posted.transaction.id,
        created=posted.created,
    )
