"""Beneficiary payouts (bank transfers): read endpoints for users, operations endpoints for admins.

There is no "send a transfer" endpoint: transfers only come from split runs (automatic or Run
Now, which already require an Idempotency-Key). The admin endpoints here can't create a second
transfer either: they only run the same worker, which follows the payout's state machine (send
once, check before retrying). Repeating them is safe by design.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from starlette.concurrency import run_in_threadpool

from app.api.auth import E401, E403
from app.api.deps import Ctx, CurrentAdmin, CurrentUser, DbSession
from app.core.errors import ErrorResponse
from app.core.rate_limit import RateLimit
from app.models.payout import PayoutStatus
from app.providers.registry import get_payment_router
from app.providers.router import RegionRouter
from app.schemas.common import PageParams, Pagination, page_params
from app.schemas.payouts import (
    AdminPayoutDetail,
    AdminPayoutListResponse,
    AdminPayoutSummary,
    AttemptResponse,
    PayoutDetail,
    PayoutListResponse,
    PayoutSummary,
    TransferSetupResponse,
    WorkerRunResponse,
)
from app.services import audit, payouts

router = APIRouter(prefix="/v1/payouts", tags=["Payouts"])
admin_router = APIRouter(prefix="/v1/admin/payouts", tags=["Admin payouts"])

Page = Annotated[PageParams, Depends(page_params)]
PaymentRouter = Annotated[RegionRouter, Depends(get_payment_router)]
AUTH_ERRORS = {**E401, **E403}
E404 = {404: {"model": ErrorResponse, "description": "Not found, or not yours"}}
# Each worker run can spend proxy requests (Fixie free plan: 500 a month), so admins can't hammer it.
WORKER_RATE = Depends(RateLimit("admin_payout_worker", limit=10, window_seconds=60))


# --- User endpoints ------------------------------------------------------------


@router.get(
    "",
    response_model=PayoutListResponse,
    responses=AUTH_ERRORS,
    summary="Your beneficiary transfers",
    description="Newest first. Filter by `status` (pending, retrying, success, failed), `beneficiary_id` or "
    "`split_execution_id`. Pending and retrying transfers are never shown as failed (FR-23).",
)
def list_my_payouts(
    current: CurrentUser,
    db: DbSession,
    page: Page,
    status: Annotated[PayoutStatus | None, Query()] = None,
    beneficiary_id: Annotated[uuid.UUID | None, Query()] = None,
    split_execution_id: Annotated[uuid.UUID | None, Query()] = None,
) -> PayoutListResponse:
    rows, total = payouts.list_payouts(
        db,
        user_id=current.account.id,
        status=status,
        beneficiary_id=beneficiary_id,
        split_execution_id=split_execution_id,
        limit=page.limit,
        offset=page.offset,
    )
    return PayoutListResponse(
        data=[PayoutSummary(**PayoutSummary.fields_of(p)) for p in rows],
        pagination=Pagination(limit=page.limit, offset=page.offset, total=total),
    )


@router.get(
    "/{payout_id}",
    response_model=PayoutDetail,
    responses={**AUTH_ERRORS, **E404},
    summary="One transfer with every attempt (FR-28)",
    description="Every send and status check, in order, with its outcome. Links back to the split run and "
    "allocation (and from there to the salary payment and rule).",
)
def get_my_payout(payout_id: uuid.UUID, current: CurrentUser, db: DbSession) -> PayoutDetail:
    p = payouts.get_payout(db, payout_id, user_id=current.account.id)
    return PayoutDetail(
        **PayoutSummary.fields_of(p), attempts_log=[AttemptResponse.of(a) for a in payouts.attempts_of(db, p.id)]
    )


# --- Admin endpoints -------------------------------------------------------------


def _admin_detail(db: DbSession, payout_id: uuid.UUID) -> AdminPayoutDetail:
    p = payouts.get_payout(db, payout_id, user_id=None)
    return AdminPayoutDetail(
        **PayoutSummary.fields_of(p),
        user_id=p.user_id,
        needs_review_reason=p.needs_review_reason,
        attempts_log=[AttemptResponse.of(a) for a in payouts.attempts_of(db, p.id)],
    )


@admin_router.get(
    "",
    response_model=AdminPayoutListResponse,
    responses=AUTH_ERRORS,
    summary="All beneficiary transfers (admin)",
    description="Filter by `status`, `user_id`, `split_execution_id`, or `needs_review=true` for transfers whose "
    "provider answer contradicted a final status.",
)
def admin_list_payouts(
    current: CurrentAdmin,
    db: DbSession,
    page: Page,
    status: Annotated[PayoutStatus | None, Query()] = None,
    user_id: Annotated[uuid.UUID | None, Query()] = None,
    split_execution_id: Annotated[uuid.UUID | None, Query()] = None,
    needs_review: Annotated[bool | None, Query()] = None,
) -> AdminPayoutListResponse:
    rows, total = payouts.list_payouts(
        db,
        user_id=user_id,
        status=status,
        split_execution_id=split_execution_id,
        needs_review=needs_review,
        limit=page.limit,
        offset=page.offset,
    )
    return AdminPayoutListResponse(
        data=[
            AdminPayoutSummary(
                **PayoutSummary.fields_of(p), user_id=p.user_id, needs_review_reason=p.needs_review_reason
            )
            for p in rows
        ],
        pagination=Pagination(limit=page.limit, offset=page.offset, total=total),
    )


@admin_router.get(
    "/setup",
    response_model=TransferSetupResponse,
    responses=AUTH_ERRORS,
    summary="How transfers are sent (admin setup check)",
    description="Shows whether the transfer proxy (FIXIE_URL) and keys are configured, test mode, and the mock "
    "outcome used in test mode. Never shows a key or the proxy URL. Makes no provider call.",
)
def admin_transfer_setup(current: CurrentAdmin, payment_router: PaymentRouter) -> TransferSetupResponse:
    return TransferSetupResponse(country="NG", setup=payment_router.payments_for("NG").transfer_setup())


@admin_router.get(
    "/{payout_id}",
    response_model=AdminPayoutDetail,
    responses={**AUTH_ERRORS, **E404},
    summary="One transfer with every attempt (admin)",
)
def admin_get_payout(payout_id: uuid.UUID, current: CurrentAdmin, db: DbSession) -> AdminPayoutDetail:
    return _admin_detail(db, payout_id)


@admin_router.post(
    "/run-due",
    response_model=WorkerRunResponse,
    responses=AUTH_ERRORS,
    summary="Run the payout worker now (admin)",
    description="Sends due transfers, checks uncertain or pending ones with the provider, and schedules or makes "
    "retries. The same thing runs automatically after every split (and on the scheduler from stage 8). Safe to "
    "repeat: it can never send a transfer twice.",
    dependencies=[WORKER_RATE],
)
async def admin_run_due(
    current: CurrentAdmin, db: DbSession, ctx: Ctx, payment_router: PaymentRouter
) -> WorkerRunResponse:
    report = await payouts.process_due(db, payment_router.payments_for, source="admin")

    def _audit() -> None:
        audit.record(
            db, ctx, "admin.payouts_run_due", actor_type="admin", actor_id=current.account.id, details=report.as_dict()
        )
        db.commit()

    await run_in_threadpool(_audit)
    return WorkerRunResponse(**report.as_dict())


@admin_router.post(
    "/{payout_id}/reconcile",
    response_model=AdminPayoutDetail,
    responses={**AUTH_ERRORS, **E404},
    summary="Check or retry one transfer now (admin)",
    description="If the last attempt is pending or uncertain, asks the provider for its status (reconciliation). "
    "If the last attempt definitely failed and attempts remain, sends the retry now. A final transfer is left "
    "as it is. Safe to repeat.",
    dependencies=[WORKER_RATE],
)
async def admin_reconcile_payout(
    payout_id: uuid.UUID, current: CurrentAdmin, db: DbSession, ctx: Ctx, payment_router: PaymentRouter
) -> AdminPayoutDetail:
    def _pull_forward() -> None:
        payouts.get_payout(db, payout_id, user_id=None)  # 404 if unknown
        payout = payouts.make_due_now(db, payout_id)
        audit.record(
            db,
            ctx,
            "admin.payout_reconciled",
            actor_type="admin",
            actor_id=current.account.id,
            target_type="payout",
            target_id=payout_id,
            details={"status_before": payout.status},
        )
        db.commit()

    await run_in_threadpool(_pull_forward)
    await payouts.process_due(db, payment_router.payments_for, payout_id=payout_id, source="admin")
    return await run_in_threadpool(_admin_detail, db, payout_id)
