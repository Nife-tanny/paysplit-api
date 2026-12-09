"""Split history, Run Now (FR-18 to FR-20) and Move to Salary Account (FR-11).

Automatic splits have no endpoint: a confirmed salary payment starts them (stage 5's
webhook / admin check). Run Now is two steps, like a bank transfer screen:
1. POST /v1/splits/run-now/preview: what would happen (nothing moves);
2. POST /v1/splits/run-now with the preview's token + confirm: true + an Idempotency-Key.
If rules or funds changed in between, step 2 answers 409 preview_outdated.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Query, Response, status
from starlette.concurrency import run_in_threadpool

from app.api.auth import E401, E403
from app.api.deps import AuthenticatedUser, Ctx, CurrentAdmin, CurrentUser, DbSession, Mailer, require_eligible
from app.core.errors import ErrorResponse
from app.core.rate_limit import RateLimit
from app.models.split import AllocationStatus, ExecutionStatus, ExecutionTrigger, SkipReason, SplitExecution
from app.models.split_rule import AllocationType, DestinationType
from app.providers.registry import get_payment_router
from app.providers.router import RegionRouter
from app.schemas.common import Money, PageParams, Pagination, page_params
from app.schemas.payouts import TransferSummary
from app.schemas.split_rules import format_bps
from app.schemas.splits import (
    SKIP_LABELS,
    STATUS_LABELS,
    AdminExecutionDetail,
    AdminExecutionListResponse,
    AdminExecutionSummary,
    AllocationDestination,
    AllocationMethod,
    AllocationResponse,
    ExecutionDetail,
    ExecutionListResponse,
    ExecutionSummary,
    RunNowPreviewResponse,
    RunNowRequest,
    WalletMovePreviewResponse,
    WalletMoveRequest,
    WalletMoveResponse,
)
from app.services import notifications, payouts, splits
from app.services.eligibility import RestrictedAction
from app.services.split_planner import PlannedAllocation

router = APIRouter(prefix="/v1/splits", tags=["Splits"])
wallet_move_router = APIRouter(prefix="/v1/wallets", tags=["Wallets"])
admin_router = APIRouter(prefix="/v1/admin/splits", tags=["Admin splits"])

Page = Annotated[PageParams, Depends(page_params)]
CanRunSplit = Annotated[AuthenticatedUser, Depends(require_eligible(RestrictedAction.RUN_SPLIT))]
CanMove = Annotated[AuthenticatedUser, Depends(require_eligible(RestrictedAction.MOVE_WALLET_TO_SALARY))]
AUTH_ERRORS = {**E401, **E403}
E404 = {404: {"model": ErrorResponse, "description": "Not found, or not yours"}}
CURRENCY = "NGN"
IdempotencyKey = Annotated[
    str,
    Header(
        alias="Idempotency-Key",
        min_length=8,
        max_length=100,
        pattern=r"^[A-Za-z0-9_\-:.]+$",
        description="A unique value per request (e.g. a UUID). Retrying with the same key never moves money twice.",
    ),
]
MONEY_RATE = Depends(RateLimit("split_money_action", limit=20, window_seconds=60))


# --- Building responses ------------------------------------------------------


def _method(allocation_type: str, fixed_kobo: int | None, bps: int | None) -> AllocationMethod:
    if allocation_type == AllocationType.FIXED.value:
        return AllocationMethod(type=AllocationType.FIXED, fixed_amount=Money.of(fixed_kobo or 0, CURRENCY))
    return AllocationMethod(type=AllocationType.PERCENTAGE, percentage_bps=bps, percentage=format_bps(bps or 0))


def _label(status_value: AllocationStatus, reason: SkipReason | None) -> str:
    if reason is not None:
        return SKIP_LABELS[reason]
    return {
        AllocationStatus.SUCCESSFUL: "Successful",
        AllocationStatus.PENDING: "Pending — transfer awaiting confirmation",
        AllocationStatus.FAILED: "Failed — money returned to your salary account",
    }.get(status_value, status_value.value)


def _planned(a: PlannedAllocation) -> AllocationResponse:
    rule = a.rule
    return AllocationResponse(
        position=a.position,
        split_rule_id=rule.rule_id,
        priority=rule.priority,
        destination=AllocationDestination(
            type=rule.destination_type, id=rule.destination_id, name=rule.destination_name
        ),
        allocation=_method(rule.allocation_type.value, rule.fixed_amount_kobo, rule.percentage_bps),
        requested=Money.of(a.requested_kobo, CURRENCY),
        allocated=Money.of(a.allocated_kobo, CURRENCY),
        available_before=Money.of(a.available_before_kobo, CURRENCY),
        status=a.status,
        skip_reason=a.skip_reason,
        status_label=_label(a.status, a.skip_reason),
    )


def _summary_fields(e: SplitExecution) -> dict:
    status_value = ExecutionStatus(e.status)
    return {
        "id": e.id,
        "trigger": ExecutionTrigger(e.trigger),
        "status": status_value,
        "status_label": STATUS_LABELS[status_value],
        "salary_payment_id": e.salary_payment_id,
        "base_amount": Money.of(e.base_amount_kobo, e.currency),
        "available": Money.of(e.available_kobo, e.currency),
        "allocated_to_wallets": Money.of(e.allocated_to_wallets_kobo, e.currency),
        "allocated_to_beneficiaries": Money.of(e.allocated_to_beneficiaries_kobo, e.currency),
        "remaining": Money.of(e.remaining_kobo, e.currency),
        "note": e.note,
        "created_at": e.created_at,
        "completed_at": e.completed_at,
    }


def _allocations(db: DbSession, execution_id: uuid.UUID) -> list[AllocationResponse]:
    out = []
    rows = splits.allocations_of(db, execution_id)
    transfers = payouts.payouts_by_allocation(db, [a.id for a in rows])
    for a in rows:
        status_value = AllocationStatus(a.status)
        reason = SkipReason(a.skip_reason) if a.skip_reason else None
        destination_id = a.wallet_id if a.destination_type == DestinationType.WALLET.value else a.beneficiary_id
        out.append(
            AllocationResponse(
                position=a.position,
                split_rule_id=a.split_rule_id,
                priority=a.priority,
                destination=AllocationDestination(
                    type=DestinationType(a.destination_type),
                    id=destination_id,  # type: ignore[arg-type]
                    name=a.destination_name,
                ),
                allocation=_method(a.allocation_type, a.fixed_amount_kobo, a.percentage_bps),
                requested=Money.of(a.requested_kobo, CURRENCY),
                allocated=Money.of(a.allocated_kobo, CURRENCY),
                available_before=Money.of(a.available_before_kobo, CURRENCY),
                status=status_value,
                skip_reason=reason,
                status_label=_label(status_value, reason),
                transfer=TransferSummary.of(transfers[a.id]) if a.id in transfers else None,
            )
        )
    return out


def _detail(db: DbSession, e: SplitExecution) -> ExecutionDetail:
    return ExecutionDetail(**_summary_fields(e), allocations=_allocations(db, e.id))


def _preview_response(preview: splits.RunNowPreview) -> RunNowPreviewResponse:
    p = preview.plan
    message = (
        "Review the allocations below, then confirm with POST /v1/splits/run-now."
        if preview.can_run
        else splits.REASON_MESSAGES[preview.reason or ""]
    )
    return RunNowPreviewResponse(
        can_run=preview.can_run,
        reason=preview.reason,  # type: ignore[arg-type]
        message=message,
        preview_token=preview.token,
        available=Money.of(p.available_kobo, CURRENCY),
        allocations=[_planned(a) for a in p.allocations],
        allocated_to_wallets=Money.of(p.to_wallets_kobo, CURRENCY),
        allocated_to_beneficiaries=Money.of(p.to_beneficiaries_kobo, CURRENCY),
        remaining=Money.of(p.remaining_kobo, CURRENCY),
        expected_status=p.status,
        expected_status_label=STATUS_LABELS[p.status],
    )


# --- User endpoints ------------------------------------------------------------


@router.get(
    "",
    response_model=ExecutionListResponse,
    responses=AUTH_ERRORS,
    summary="Split history (FR-20)",
    description="Newest first. Each run shows the amount used, totals to wallets and beneficiaries, what stayed in "
    "the salary account, and the overall status. Filter by `trigger` and `status`.",
)
def list_splits(
    current: CurrentUser,
    db: DbSession,
    page: Page,
    trigger: Annotated[ExecutionTrigger | None, Query()] = None,
    status_filter: Annotated[ExecutionStatus | None, Query(alias="status")] = None,
) -> ExecutionListResponse:
    rows, total = splits.list_executions(
        db, user_id=current.account.id, trigger=trigger, status=status_filter, limit=page.limit, offset=page.offset
    )
    return ExecutionListResponse(
        data=[ExecutionSummary(**_summary_fields(e)) for e in rows],
        pagination=Pagination(limit=page.limit, offset=page.offset, total=total),
    )


@router.post(
    "/run-now/preview",
    response_model=RunNowPreviewResponse,
    responses={**AUTH_ERRORS, 403: {"model": ErrorResponse, "description": "kyc_required"}},
    summary="Preview Run Now (nothing moves)",
    description="Shows how your active rules would split the salary currently unallocated in your salary account. "
    "Money still waiting for its own automatic split, or held for review, is not included. Percentages apply to the "
    "available amount. Confirm with the returned `preview_token`.",
)
def preview_run_now(current: CanRunSplit, db: DbSession) -> RunNowPreviewResponse:
    return _preview_response(splits.preview_run_now(db, current.account))


@router.post(
    "/run-now",
    status_code=status.HTTP_201_CREATED,
    response_model=ExecutionDetail,
    responses={
        **AUTH_ERRORS,
        409: {
            "model": ErrorResponse,
            "description": "preview_outdated, no_active_rules, no_funds_available, nothing_to_allocate, "
            "idempotency_key_reused",
        },
    },
    summary="Run Now: execute the previewed split (FR-18)",
    description="Executes exactly the plan you previewed. Recorded separately from automatic splits "
    "(`trigger: run_now`). `201` when it ran; `200` with the same run when the Idempotency-Key was already used.",
    dependencies=[MONEY_RATE],
)
async def run_now(
    body: RunNowRequest,
    current: CanRunSplit,
    db: DbSession,
    ctx: Ctx,
    response: Response,
    idempotency_key: IdempotencyKey,
    payment_router: Annotated[RegionRouter, Depends(get_payment_router)],
    background: BackgroundTasks,
    mailer: Mailer,
) -> ExecutionDetail:
    user_id = current.account.id
    execution, created = await run_in_threadpool(
        lambda: splits.run_now(db, ctx, user_id, preview_token=body.preview_token, idempotency_key=idempotency_key)
    )
    if not created:
        response.status_code = status.HTTP_200_OK
    else:
        # Send this run's beneficiary transfers right after answering (the response shows them pending).
        background.add_task(payouts.process_due_in_background, payment_router.payments_for)
        background.add_task(notifications.deliver_in_background, mailer)
    return await run_in_threadpool(_detail, db, execution)


@router.get(
    "/{execution_id}",
    response_model=ExecutionDetail,
    responses={**AUTH_ERRORS, **E404},
    summary="One split run with its full breakdown (FR-20)",
    description="Each rule in evaluation order: destination, requested and actual amount, priority, status, and the "
    "reason for any skip. Kept as it was, even if the rule or destination is edited or deleted later.",
)
def get_split(execution_id: uuid.UUID, current: CurrentUser, db: DbSession) -> ExecutionDetail:
    return _detail(db, splits.get_execution(db, execution_id, user_id=current.account.id))


# --- FR-11: Move to Salary Account ---------------------------------------------


@wallet_move_router.post(
    "/{wallet_id}/move-to-salary/preview",
    response_model=WalletMovePreviewResponse,
    responses={**AUTH_ERRORS, **E404, 409: {"model": ErrorResponse, "description": "insufficient_funds"}},
    summary="Preview moving money from a wallet to your salary account (FR-11)",
    description="Shows the source wallet, destination, amount, fee (always ₦0.00: an internal move) and the "
    "balances afterwards. Nothing moves.",
)
def preview_wallet_move(
    wallet_id: uuid.UUID, body: WalletMoveRequest, current: CanMove, db: DbSession
) -> WalletMovePreviewResponse:
    move = splits.preview_wallet_move(db, current.account, wallet_id, body.amount_kobo)
    return WalletMovePreviewResponse(
        wallet_id=move.wallet.id,
        wallet_name=move.wallet.name,
        amount=Money.of(move.amount_kobo, CURRENCY),
        fee=Money.of(0, CURRENCY),
        wallet_balance_after=Money.of(move.wallet_balance_after_kobo, CURRENCY),
        salary_balance_after=Money.of(move.salary_balance_after_kobo, CURRENCY),
    )


@wallet_move_router.post(
    "/{wallet_id}/move-to-salary",
    status_code=status.HTTP_201_CREATED,
    response_model=WalletMoveResponse,
    responses={
        **AUTH_ERRORS,
        **E404,
        409: {"model": ErrorResponse, "description": "insufficient_funds, reference_conflict (key reused)"},
    },
    summary="Move to Salary Account (FR-11)",
    description="An internal ledger move from your wallet back to your salary account; it is not a beneficiary "
    "transfer. Needs an Idempotency-Key: a retry with the same key returns the first result (`200`, "
    "`replayed: true`) and never moves the money twice; the same key with a different amount is refused.",
    dependencies=[MONEY_RATE],
)
def move_wallet_to_salary(
    wallet_id: uuid.UUID,
    body: WalletMoveRequest,
    current: CanMove,
    db: DbSession,
    ctx: Ctx,
    response: Response,
    idempotency_key: IdempotencyKey,
) -> WalletMoveResponse:
    move = splits.move_wallet_to_salary(db, ctx, current.account.id, wallet_id, body.amount_kobo, idempotency_key)
    if not move.created:
        response.status_code = status.HTTP_200_OK
    assert move.ledger_transaction_id is not None  # noqa: S101
    return WalletMoveResponse(
        wallet_id=move.wallet.id,
        wallet_name=move.wallet.name,
        amount=Money.of(move.amount_kobo, CURRENCY),
        fee=Money.of(0, CURRENCY),
        wallet_balance_after=Money.of(move.wallet_balance_after_kobo, CURRENCY),
        salary_balance_after=Money.of(move.salary_balance_after_kobo, CURRENCY),
        ledger_transaction_id=move.ledger_transaction_id,
        replayed=not move.created,
    )


# --- Admin (FR-32: inspect the split a pay-in produced) ------------------------------


@admin_router.get(
    "",
    response_model=AdminExecutionListResponse,
    responses=AUTH_ERRORS,
    summary="All split runs (admin)",
    description="Filter by `user_id`, `salary_payment_id` (the split an admin pay-in produced), `trigger`, `status`.",
)
def admin_list_splits(
    current: CurrentAdmin,
    db: DbSession,
    page: Page,
    user_id: Annotated[uuid.UUID | None, Query()] = None,
    salary_payment_id: Annotated[uuid.UUID | None, Query()] = None,
    trigger: Annotated[ExecutionTrigger | None, Query()] = None,
    status_filter: Annotated[ExecutionStatus | None, Query(alias="status")] = None,
) -> AdminExecutionListResponse:
    rows, total = splits.list_executions(
        db,
        user_id=user_id,
        trigger=trigger,
        status=status_filter,
        salary_payment_id=salary_payment_id,
        limit=page.limit,
        offset=page.offset,
    )
    return AdminExecutionListResponse(
        data=[AdminExecutionSummary(**_summary_fields(e), user_id=e.user_id) for e in rows],
        pagination=Pagination(limit=page.limit, offset=page.offset, total=total),
    )


@admin_router.get(
    "/{execution_id}",
    response_model=AdminExecutionDetail,
    responses={**AUTH_ERRORS, **E404},
    summary="One split run with its breakdown (admin)",
)
def admin_get_split(execution_id: uuid.UUID, current: CurrentAdmin, db: DbSession) -> AdminExecutionDetail:
    e = splits.get_execution(db, execution_id, user_id=None)
    return AdminExecutionDetail(**_summary_fields(e), user_id=e.user_id, allocations=_allocations(db, e.id))
