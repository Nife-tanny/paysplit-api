"""The signed-in user's salary account and salary payments (FR-07).

GET is always allowed (it shows the status and the next step). Creating the
account needs KYC approval (FR-06 "receive salary"), checked on the server.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Response, status
from starlette.concurrency import run_in_threadpool

from app.api.auth import E401, E403
from app.api.deps import AuthenticatedUser, Ctx, CurrentUser, DbSession, require_eligible
from app.core.errors import AppError, ErrorResponse
from app.core.rate_limit import RateLimit
from app.models.salary import IdentitySource, SalaryAccount, SalaryPayment
from app.providers.registry import get_payment_router, get_verification_router
from app.providers.router import RegionRouter, UnsupportedCountry
from app.schemas.common import Money, PageParams, Pagination, page_params
from app.schemas.salary import SalaryAccountResponse, SalaryPaymentListResponse, SalaryPaymentResponse
from app.services import payins, salary_accounts
from app.services.eligibility import RestrictedAction

router = APIRouter(prefix="/v1", tags=["Salary account"])

EligibleForSalary = Annotated[AuthenticatedUser, Depends(require_eligible(RestrictedAction.RECEIVE_SALARY))]
PaymentRouter = Annotated[RegionRouter, Depends(get_payment_router)]
VerificationRouter = Annotated[RegionRouter, Depends(get_verification_router)]
Page = Annotated[PageParams, Depends(page_params)]
AUTH_ERRORS = {**E401, **E403}

NEXT_STEPS = {
    "not_created": "Create your salary account: POST /v1/salary-account (identity verification required).",
    "pending": "Your account is being created. Check again in a minute.",
    "failed": "Creating the account failed. Try again: POST /v1/salary-account.",
    "active": None,
}


def account_response(account: SalaryAccount | None) -> SalaryAccountResponse:
    if account is None:
        return SalaryAccountResponse(
            status="not_created",
            account_number=None,
            account_name=None,
            bank_name=None,
            provider=None,
            identity_type=None,
            sandbox_identity=False,
            failure_reason=None,
            next_step=NEXT_STEPS["not_created"],
            created_at=None,
            activated_at=None,
        )
    return SalaryAccountResponse(
        status=account.status,  # type: ignore[arg-type]
        account_number=account.account_number,
        account_name=account.account_name,
        bank_name=account.bank_name,
        provider=account.provider,
        identity_type=account.identity_type,  # type: ignore[arg-type]
        sandbox_identity=account.identity_source == IdentitySource.SANDBOX_TEST_NUMBER.value,
        failure_reason=account.failure_reason,
        next_step=NEXT_STEPS[account.status],
        created_at=account.created_at,
        activated_at=account.activated_at,
    )


def payment_response(payment: SalaryPayment) -> SalaryPaymentResponse:
    return SalaryPaymentResponse(
        id=payment.id,
        source=payment.source,  # type: ignore[arg-type]
        status=payment.status,  # type: ignore[arg-type]
        amount=Money.of(payment.amount_kobo, payment.currency),
        provider_fee=Money.of(payment.fee_kobo, payment.currency),
        provider=payment.provider,
        split_eligible=payment.split_eligible,
        hold_reason=payment.hold_reason,
        confirmed_at=payment.confirmed_at,
        created_at=payment.created_at,
    )


@router.get(
    "/salary-account",
    response_model=SalaryAccountResponse,
    responses=AUTH_ERRORS,
    summary="My salary account (FR-07)",
    description="Status (`not_created`, `pending`, `active`, `failed`), details once active, and the next step.",
)
def get_salary_account(current: CurrentUser, db: DbSession) -> SalaryAccountResponse:
    return account_response(salary_accounts.get_account(db, current.account.id))


@router.post(
    "/salary-account",
    response_model=SalaryAccountResponse,
    responses={
        **AUTH_ERRORS,
        409: {"model": ErrorResponse, "description": "salary_account_pending, or reverify_with_bvn"},
        503: {"model": ErrorResponse, "description": "The provider is unavailable; try again"},
    },
    summary="Create my salary account (FR-07)",
    description=(
        "Needs identity verification (`403 kyc_required`). Opens a dedicated account at the payment provider using "
        "the BVN or NIN your verification confirmed (PaySplit never stores it). Calling it again returns the same "
        "account: never a second one. `201` when created now, `200` when it already existed."
    ),
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(RateLimit("salary_account_create", limit=5, window_seconds=300))],
)
async def create_salary_account(
    current: EligibleForSalary,
    db: DbSession,
    ctx: Ctx,
    response: Response,
    payment_router: PaymentRouter,
    verification_router: VerificationRouter,
) -> SalaryAccountResponse:
    country = current.account.country or ""
    try:
        payments = payment_router.payments_for(country)
        verification = verification_router.verification_for(country)
    except UnsupportedCountry as exc:
        raise AppError("country_not_supported", "Salary accounts aren't available in your country yet.", 422) from exc
    account, created = await salary_accounts.provision(db, ctx, current.account, payments, verification)
    if not created:
        response.status_code = status.HTTP_200_OK
    return await run_in_threadpool(account_response, account)


@router.get(
    "/salary-payments",
    response_model=SalaryPaymentListResponse,
    responses=AUTH_ERRORS,
    summary="Salary payments I received",
    description="Newest first. Only provider-confirmed payments count as received (`status: confirmed`).",
)
def list_my_payments(current: CurrentUser, db: DbSession, page: Page) -> SalaryPaymentListResponse:
    rows, total = payins.list_payments(
        db, user_id=current.account.id, status=None, limit=page.limit, offset=page.offset
    )
    return SalaryPaymentListResponse(
        data=[payment_response(p) for p in rows],
        pagination=Pagination(limit=page.limit, offset=page.offset, total=total),
    )
