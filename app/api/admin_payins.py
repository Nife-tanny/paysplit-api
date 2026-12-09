"""Admin salary pay-ins (FR-32) and the platform salary payment list.

A pay-in goes through the REAL provider: Flutterwave test mode creates a bank-transfer
charge that completes by itself and fires a signed charge.completed webhook. That
webhook (or "check now" below) is what credits the user, exactly like a real salary.

POST requires an `Idempotency-Key` header: retrying the same request (same key and
body) returns the first pay-in instead of paying twice.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Query, Response, status
from starlette.concurrency import run_in_threadpool

from app.api.auth import E401, E403
from app.api.deps import Ctx, CurrentAdmin, DbSession, Mailer
from app.core.errors import AppError, ErrorResponse
from app.core.logging import get_logger
from app.core.rate_limit import RateLimit
from app.models.salary import PaymentSource, PaymentStatus, SalaryPayment
from app.models.user import User
from app.providers.registry import get_payment_router
from app.providers.router import RegionRouter
from app.providers.types import Money as ProviderMoney
from app.providers.types import ProviderError
from app.schemas.common import Money, PageParams, Pagination, page_params
from app.schemas.salary import AdminPayinRequest, AdminSalaryPaymentListResponse, AdminSalaryPaymentResponse
from app.services import notifications, payins, payouts

router = APIRouter(prefix="/v1/admin/salary-payins", tags=["Admin salary pay-ins"])
logger = get_logger(__name__)

PaymentRouter = Annotated[RegionRouter, Depends(get_payment_router)]
Page = Annotated[PageParams, Depends(page_params)]
AUTH_ERRORS = {**E401, **E403}
IdempotencyKey = Annotated[
    str,
    Header(
        alias="Idempotency-Key",
        min_length=8,
        max_length=100,
        pattern=r"^[A-Za-z0-9_\-:.]+$",
        description="A unique value per pay-in (e.g. a UUID). Reuse it to retry safely.",
    ),
]


def _response(payment: SalaryPayment, outcome: str | None = None) -> AdminSalaryPaymentResponse:
    return AdminSalaryPaymentResponse(
        id=payment.id,
        user_id=payment.user_id,
        source=PaymentSource(payment.source),
        status=PaymentStatus(payment.status),
        amount=Money.of(payment.amount_kobo, payment.currency),
        provider_fee=Money.of(payment.fee_kobo, payment.currency),
        provider=payment.provider,
        split_eligible=payment.split_eligible,
        hold_reason=payment.hold_reason,
        confirmed_at=payment.confirmed_at,
        created_at=payment.created_at,
        reference=payment.reference,
        provider_transaction_id=payment.provider_transaction_id,
        provider_status=payment.provider_status,
        confirmed_by=payment.confirmed_by,
        outcome=outcome,
    )


def _payments_provider(payment_router: RegionRouter, db: DbSession, user_id: uuid.UUID):  # noqa: ANN202
    user = db.get(User, user_id)
    return payment_router.payments_for((user.country if user else None) or "NG")


@router.post(
    "",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=AdminSalaryPaymentResponse,
    responses={
        **AUTH_ERRORS,
        404: {"model": ErrorResponse},
        409: {
            "model": ErrorResponse,
            "description": "user_not_verified, no_salary_account, idempotency_key_reused, admin_payin_test_mode_only",
        },
        503: {"model": ErrorResponse, "description": "Provider unavailable"},
    },
    summary="Send a test salary pay-in to a verified user (FR-32)",
    description=(
        "Only to users with approved KYC and an active salary account, within their pay-in limit. Starts a real "
        "Flutterwave test-mode payment (`202`, status `pending`). The user is credited when Flutterwave confirms it "
        "(webhook), or when you call `POST /{id}/check`. Same `Idempotency-Key` + same body returns the same pay-in. "
        "Refused with live provider keys, so test money can never look like a real salary (FR-32)."
    ),
    dependencies=[Depends(RateLimit("admin_payin", limit=30, window_seconds=60))],
)
async def create_payin(
    body: AdminPayinRequest,
    current: CurrentAdmin,
    db: DbSession,
    ctx: Ctx,
    response: Response,
    payment_router: PaymentRouter,
    idempotency_key: IdempotencyKey,
) -> AdminSalaryPaymentResponse:
    admin_id = current.account.id
    test_mode = (await run_in_threadpool(_payments_provider, payment_router, db, body.user_id)).is_test_mode
    payment, created = await run_in_threadpool(
        lambda: payins.start_admin_payin(
            db,
            ctx,
            admin_id,
            user_id=body.user_id,
            amount_kobo=body.amount_kobo,
            idempotency_key=idempotency_key,
            provider_test_mode=test_mode,
        )
    )
    if not created:
        response.status_code = status.HTTP_200_OK
        return await run_in_threadpool(_response, payment, "replayed")
    reference, amount, user_id = payment.reference or "", payment.amount_kobo, payment.user_id
    provider = await run_in_threadpool(_payments_provider, payment_router, db, user_id)
    email = await run_in_threadpool(lambda: db.get(User, user_id).email)  # type: ignore[union-attr]
    try:
        await provider.create_payin_charge(reference, ProviderMoney(amount), email)
    except ProviderError as exc:
        # Uncertain: the charge may or may not exist. It stays pending; "check" asks the provider.
        logger.warning("admin_payin_charge_error", reason=str(exc))
        raise AppError(
            "provider_unavailable",
            "The provider didn't confirm the pay-in. It stays pending: use POST /{id}/check to find out what happened.",
            503,
            details={"payment_id": str(payment.id)},
        ) from exc
    return await run_in_threadpool(_response, payment, "started")


@router.post(
    "/{payment_id}/check",
    response_model=AdminSalaryPaymentResponse,
    responses={**AUTH_ERRORS, 404: {"model": ErrorResponse}, 503: {"model": ErrorResponse}},
    summary="Ask the provider now whether a pay-in succeeded (reconcile)",
    description=(
        "Use when the webhook hasn't arrived (e.g. not deployed yet). Credits the user exactly once if the provider "
        "says the payment succeeded: a later webhook for the same payment is recognised as a duplicate."
    ),
    dependencies=[Depends(RateLimit("admin_payin_check", limit=60, window_seconds=60))],
)
async def check_payin(
    payment_id: uuid.UUID,
    current: CurrentAdmin,
    db: DbSession,
    ctx: Ctx,
    payment_router: PaymentRouter,
    background: BackgroundTasks,
    mailer: Mailer,
) -> AdminSalaryPaymentResponse:
    admin_id = current.account.id
    payment = await run_in_threadpool(payins.get_payment, db, payment_id)
    if payment.source != PaymentSource.ADMIN_PAYIN.value:
        raise AppError("not_an_admin_payin", "Only admin pay-ins can be checked here.", 409)
    reference, user_id = payment.reference or "", payment.user_id
    provider = await run_in_threadpool(_payments_provider, payment_router, db, user_id)
    try:
        result = await provider.find_payin(reference)
    except ProviderError as exc:
        raise AppError("provider_unavailable", "The provider couldn't be reached. Try again.", 503) from exc
    if result is None:
        payment = await run_in_threadpool(payins.mark_admin_payin_unknown, db, payment_id)
        return await run_in_threadpool(_response, payment, "not_found_at_provider")
    outcome = await run_in_threadpool(payins.apply_admin_check, db, ctx, admin_id, result)
    # The credit may have produced a split with beneficiary transfers: send them after answering.
    background.add_task(payouts.process_due_in_background, payment_router.payments_for)
    background.add_task(notifications.deliver_in_background, mailer)
    payment = await run_in_threadpool(payins.get_payment, db, payment_id)
    return await run_in_threadpool(_response, payment, outcome.outcome)


@router.get(
    "",
    response_model=AdminSalaryPaymentListResponse,
    responses=AUTH_ERRORS,
    summary="Platform salary payments (FR-30, basic)",
    description="Newest first; filter by user and status. Full admin views arrive in stage 10.",
)
def list_payins(
    current: CurrentAdmin,
    db: DbSession,
    page: Page,
    user_id: Annotated[uuid.UUID | None, Query()] = None,
    status_filter: Annotated[PaymentStatus | None, Query(alias="status")] = None,
) -> AdminSalaryPaymentListResponse:
    rows, total = payins.list_payments(db, user_id=user_id, status=status_filter, limit=page.limit, offset=page.offset)
    return AdminSalaryPaymentListResponse(
        data=[_response(p) for p in rows], pagination=Pagination(limit=page.limit, offset=page.offset, total=total)
    )
