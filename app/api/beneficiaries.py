"""Bank list and beneficiary endpoints (/v1/banks, /v1/beneficiaries). FR-12, FR-13.

Allowed before KYC approval (FR-06): saving a beneficiary is configuration and
never sends money. Sending money is stage 7, behind the KYC check.

Some endpoints are `async` because they call providers over the network (bank list,
account-name lookup). Their database work runs in a worker thread
(`run_in_threadpool`) because the database driver is synchronous.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response, status
from starlette.concurrency import run_in_threadpool

from app.api.auth import E401, E403
from app.api.deps import Ctx, CurrentUser, DbSession
from app.core.errors import AppError, ErrorResponse
from app.core.rate_limit import RateLimit
from app.models.beneficiary import Beneficiary, BeneficiaryCategory
from app.providers.account_lookup import AccountNameResolver
from app.providers.registry import get_account_name_resolver, get_payment_router
from app.providers.router import RegionRouter, UnsupportedCountry
from app.providers.types import Bank
from app.schemas.beneficiaries import (
    BankListResponse,
    BankResponse,
    BeneficiaryCategoryResponse,
    BeneficiaryListResponse,
    BeneficiaryResponse,
    CreateBeneficiaryRequest,
    LinkedRule,
    ResolveAccountRequest,
    ResolveAccountResponse,
    UpdateBeneficiaryRequest,
    mask_account_number,
)
from app.schemas.common import PageParams, Pagination, page_params
from app.services import account_names, beneficiaries
from app.services.banks import BankList, bank_directory
from app.services.beneficiaries import BeneficiaryView

banks_router = APIRouter(prefix="/v1/banks", tags=["Beneficiaries"])
router = APIRouter(prefix="/v1/beneficiaries", tags=["Beneficiaries"])

Resolver = Annotated[AccountNameResolver, Depends(get_account_name_resolver)]
PaymentRouter = Annotated[RegionRouter, Depends(get_payment_router)]
Page = Annotated[PageParams, Depends(page_params)]

AUTH_ERRORS = {**E401, **E403}
E404 = {404: {"model": ErrorResponse, "description": "Beneficiary not found (or not yours)"}}
E409 = {409: {"model": ErrorResponse, "description": "Conflict (duplicate account, rule exists, rule active...)"}}
E422 = {422: {"model": ErrorResponse, "description": "Invalid input, unsupported bank or account_not_found"}}

UNVERIFIED_MESSAGE = (
    "We couldn't confirm the account name right now (the bank lookup is unavailable). You can still save "
    "the beneficiary; its name is checked again before any split rule paying it can be activated."
)
# Only count lookups that reach the provider per IP; the per-user hourly limit lives in the service.
LOOKUP_RATE = Depends(RateLimit("account_lookup", limit=20, window_seconds=60))


async def _banks(user_country: str | None, payment_router: RegionRouter) -> BankList:
    try:
        provider = payment_router.payments_for(user_country or "NG")
    except UnsupportedCountry:
        provider = payment_router.payments_for("NG")  # Nigeria is the only market at launch
    return await bank_directory.get(provider)


async def _supported_bank(code: str, user_country: str | None, payment_router: RegionRouter) -> Bank:
    bank = (await _banks(user_country, payment_router)).find(code)
    if bank is None:
        raise AppError("bank_not_supported", "This bank isn't supported. Pick one from GET /v1/banks.", 422)
    return bank


def _response(view: BeneficiaryView) -> BeneficiaryResponse:
    b: Beneficiary = view.beneficiary
    rule = view.split_rule
    return BeneficiaryResponse(
        id=b.id,
        name=b.name,
        category=BeneficiaryCategory(b.category),
        bank_code=b.bank_code,
        bank_name=b.bank_name,
        account_number_masked=mask_account_number(b.account_number),
        account_name=b.account_name,
        name_status=b.name_status,
        name_verified_at=b.name_verified_at,
        narration=b.narration,
        currency=b.currency,
        status="deleted" if b.is_deleted else "active",
        split_rule=LinkedRule(id=rule.id, name=rule.name, status=rule.status) if rule else None,
        created_at=b.created_at,
        updated_at=b.updated_at,
        deleted_at=b.deleted_at,
    )


@banks_router.get(
    "",
    response_model=BankListResponse,
    responses=AUTH_ERRORS,
    summary="Banks a beneficiary can be paid at (FR-12)",
    description="From the payment provider (cached for 6 hours). Use `code` as `bank_code`.",
)
async def list_banks(current: CurrentUser, payment_router: PaymentRouter) -> BankListResponse:
    banks = await _banks(current.account.country, payment_router)
    return BankListResponse(data=[BankResponse(code=b.code, name=b.name) for b in banks.banks], source=banks.source)


@router.get("/categories", response_model=BeneficiaryCategoryResponse, responses=AUTH_ERRORS, summary="Categories")
def list_categories(current: CurrentUser) -> BeneficiaryCategoryResponse:
    return BeneficiaryCategoryResponse(data=list(BeneficiaryCategory))


@router.post(
    "/resolve-account",
    response_model=ResolveAccountResponse,
    responses={**AUTH_ERRORS, **E422, 429: {"model": ErrorResponse, "description": "Too many lookups"}},
    summary="Look up the account holder's name before saving (FR-12)",
    description=(
        "Shows the name the bank holds so the user can confirm it before saving. Each bank account is looked "
        "up at most once (answers are cached). `name_status: unverified` means no provider could answer right "
        "now: saving is still allowed. `422 account_not_found` means the account doesn't exist at that bank. "
        f"Limited to {account_names.USER_LOOKUPS_PER_HOUR} lookups per user per hour."
    ),
    dependencies=[LOOKUP_RATE],
)
async def resolve_account(
    body: ResolveAccountRequest, current: CurrentUser, db: DbSession, resolver: Resolver, payment_router: PaymentRouter
) -> ResolveAccountResponse:
    user_id, country = current.account.id, current.account.country
    bank = await _supported_bank(body.bank_code, country, payment_router)
    check = await account_names.check_account_name(db, user_id, bank.code, body.account_number, resolver)
    return ResolveAccountResponse(
        bank_code=bank.code,
        bank_name=bank.name,
        account_number_masked=mask_account_number(body.account_number),
        name_status=check.status,
        account_name=check.account_name,
        message="Confirm this is the right person before saving." if check.verified else UNVERIFIED_MESSAGE,
    )


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=BeneficiaryResponse,
    responses={**AUTH_ERRORS, **E409, **E422},
    summary="Save a beneficiary (FR-12)",
    description=(
        "Checks the bank, looks up the account name (cached, Flutterwave first, Paystack as fallback) and saves. "
        "If no provider can answer, the beneficiary is saved with `name_status: unverified` instead of failing. "
        "Never starts a transfer. Allowed before KYC approval. Errors: `bank_not_supported`, `account_not_found` "
        "(422); `beneficiary_exists`, `beneficiary_limit_reached` (409)."
    ),
    dependencies=[LOOKUP_RATE],
)
async def create_beneficiary(
    body: CreateBeneficiaryRequest,
    current: CurrentUser,
    db: DbSession,
    ctx: Ctx,
    resolver: Resolver,
    payment_router: PaymentRouter,
) -> BeneficiaryResponse:
    user_id, country = current.account.id, current.account.country
    bank = await _supported_bank(body.bank_code, country, payment_router)
    # Refuse duplicates and the count limit BEFORE spending a provider lookup.
    await run_in_threadpool(beneficiaries.check_can_add, db, user_id, bank.code, body.account_number)
    check = await account_names.check_account_name(db, user_id, bank.code, body.account_number, resolver)
    view = await run_in_threadpool(
        lambda: beneficiaries.create_beneficiary(
            db,
            ctx,
            user_id,
            name=body.name,
            category=body.category,
            bank=bank,
            account_number=body.account_number,
            narration=body.narration,
            name_check=check,
        )
    )
    return await run_in_threadpool(_response, view)


@router.get(
    "",
    response_model=BeneficiaryListResponse,
    responses=AUTH_ERRORS,
    summary="List my beneficiaries (FR-12)",
    description="Oldest first. Deleted beneficiaries are hidden unless `include_deleted=true`.",
)
def list_beneficiaries(
    current: CurrentUser,
    db: DbSession,
    page: Page,
    category: Annotated[BeneficiaryCategory | None, Query(description="Only this category.")] = None,
    include_deleted: Annotated[bool, Query(description="Also return deleted beneficiaries.")] = False,
) -> BeneficiaryListResponse:
    views, total = beneficiaries.list_beneficiaries(
        db, current.account.id, category=category, include_deleted=include_deleted, limit=page.limit, offset=page.offset
    )
    return BeneficiaryListResponse(
        data=[_response(v) for v in views], pagination=Pagination(limit=page.limit, offset=page.offset, total=total)
    )


@router.get(
    "/{beneficiary_id}",
    response_model=BeneficiaryResponse,
    responses={**AUTH_ERRORS, **E404},
    summary="Beneficiary details (FR-13)",
    description=(
        "Account number masked. Includes the linked split rule. Transfer history arrives with payouts (stage 7)."
    ),
)
def get_beneficiary(beneficiary_id: uuid.UUID, current: CurrentUser, db: DbSession) -> BeneficiaryResponse:
    return _response(beneficiaries.get_beneficiary(db, current.account.id, beneficiary_id))


@router.patch(
    "/{beneficiary_id}",
    response_model=BeneficiaryResponse,
    responses={**AUTH_ERRORS, **E404, **E409, **E422},
    summary="Edit a beneficiary (FR-12)",
    description=(
        "Send only the fields to change. Changing `bank_code` or `account_number` is a critical change: the "
        "account name is looked up again, and it is refused with `409 rule_active` while an active split rule "
        "pays this beneficiary (pause the rule first)."
    ),
    dependencies=[LOOKUP_RATE],
)
async def update_beneficiary(
    beneficiary_id: uuid.UUID,
    body: UpdateBeneficiaryRequest,
    current: CurrentUser,
    db: DbSession,
    ctx: Ctx,
    resolver: Resolver,
    payment_router: PaymentRouter,
) -> BeneficiaryResponse:
    user_id, country = current.account.id, current.account.country
    changes = body.model_dump(exclude_unset=True)
    bank_code, account_number = changes.pop("bank_code", None), changes.pop("account_number", None)

    if bank_code is not None or account_number is not None:
        current_row = await run_in_threadpool(beneficiaries.get_for_account_change, db, user_id, beneficiary_id)
        new_code = bank_code or current_row.bank_code
        new_number = account_number or current_row.account_number
        if (new_code, new_number) != (current_row.bank_code, current_row.account_number):
            bank = await _supported_bank(new_code, country, payment_router)
            check = await account_names.check_account_name(db, user_id, bank.code, new_number, resolver)
            await run_in_threadpool(
                lambda: beneficiaries.change_account(
                    db, ctx, user_id, beneficiary_id, bank=bank, account_number=new_number, name_check=check
                )
            )
    view = await run_in_threadpool(beneficiaries.update_details, db, ctx, user_id, beneficiary_id, changes)
    return await run_in_threadpool(_response, view)


@router.post(
    "/{beneficiary_id}/verify-name",
    response_model=BeneficiaryResponse,
    responses={**AUTH_ERRORS, **E404, **E422},
    summary="Retry the account-name check for an unverified beneficiary",
    description="Does nothing if the name is already verified. Uses the cache first, then the providers.",
    dependencies=[LOOKUP_RATE],
)
async def verify_name(
    beneficiary_id: uuid.UUID, current: CurrentUser, db: DbSession, ctx: Ctx, resolver: Resolver
) -> BeneficiaryResponse:
    user_id = current.account.id
    view = await run_in_threadpool(beneficiaries.get_beneficiary, db, user_id, beneficiary_id)
    b = view.beneficiary
    if not b.is_name_verified and not b.is_deleted:
        check = await account_names.check_account_name(db, user_id, b.bank_code, b.account_number, resolver)
        view = await run_in_threadpool(beneficiaries.record_name_check, db, ctx, user_id, beneficiary_id, check)
    return await run_in_threadpool(_response, view)


@router.delete(
    "/{beneficiary_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={**AUTH_ERRORS, **E404, **E409},
    summary="Delete (archive) a beneficiary (FR-12)",
    description=(
        "Refused with `409 destination_has_rule` while a split rule points here (delete the rule first). "
        "History is kept: the beneficiary stays readable with `include_deleted=true`."
    ),
)
def delete_beneficiary(beneficiary_id: uuid.UUID, current: CurrentUser, db: DbSession, ctx: Ctx) -> Response:
    beneficiaries.delete_beneficiary(db, ctx, current.account.id, beneficiary_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
