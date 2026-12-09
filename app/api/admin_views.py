"""Admin views (FR-30 to FR-33), stage 10: platform numbers, users, salary transactions,
pre-pay-in review, and the admin's own profile. Every endpoint requires an ADMIN token."""

import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.api.admin_payins import _response as payment_response
from app.api.auth import E401, E403
from app.api.deps import Ctx, CurrentAdmin, DbSession
from app.api.splits import _allocations, _method, _planned, _summary_fields
from app.core.errors import ErrorResponse
from app.core.rate_limit import RateLimit
from app.models.kyc import KycStatus
from app.models.salary import PaymentSource, PaymentStatus, SalaryAccount, SalaryPayment
from app.models.split_rule import SplitRule
from app.schemas.admin_views import (
    AdminDestinationResponse,
    AdminRuleResponse,
    AdminSalaryAccountView,
    AdminSalaryTransaction,
    AdminSalaryTransactionDetail,
    AdminSalaryTransactionList,
    AdminUserDetail,
    AdminUserListResponse,
    AdminUserSummary,
    AdminVerificationView,
    PayinPreviewResponse,
    PlatformStatsResponse,
    RuleRunResponse,
    UpdateAdminProfileRequest,
)
from app.schemas.auth import AdminResponse
from app.schemas.beneficiaries import mask_account_number
from app.schemas.common import Money, PageParams, Pagination, page_params
from app.schemas.splits import ExecutionSummary
from app.services import admin_views
from app.services.admin_views import INELIGIBLE_MESSAGES

router = APIRouter(prefix="/v1/admin", tags=["Admin views"])
Page = Annotated[PageParams, Depends(page_params)]
AUTH_ERRORS = {**E401, **E403}
E404 = {404: {"model": ErrorResponse, "description": "Not found"}}
CURRENCY = "NGN"


def _money(kobo: int) -> Money:
    return Money.of(kobo, CURRENCY)


def _account_view(account: SalaryAccount | None) -> AdminSalaryAccountView | None:
    if account is None:
        return None
    return AdminSalaryAccountView(
        status=account.status,
        bank_name=account.bank_name,
        account_number_masked=mask_account_number(account.account_number) if account.account_number else None,
        account_name=account.account_name,
        provider=account.provider,
        identity_type=account.identity_type,
        activated_at=account.activated_at,
    )


def _rule(rule: SplitRule) -> AdminRuleResponse:
    return AdminRuleResponse(
        id=rule.id,
        name=rule.name,
        destination_type=rule.destination_type,
        allocation=_method(rule.allocation_type, rule.fixed_amount_kobo, rule.percentage_bps),
        priority=rule.priority,
        status=rule.status,
        deleted=rule.deleted_at is not None,
    )


def _summary_fields_of(row: admin_views.UserRow) -> dict:
    u = row.user
    return {
        "id": u.id,
        "email": u.email,
        "first_name": u.first_name,
        "last_name": u.last_name,
        "email_verified": u.is_email_verified,
        "kyc_status": u.kyc_status,
        "kyc_status_label": row.kyc_label,
        "salary_account_status": row.salary_account.status if row.salary_account else "not_created",
        "eligible_for_payin": row.ineligible_reason is None,
        "ineligible_reason": row.ineligible_reason,
        "ineligible_message": INELIGIBLE_MESSAGES.get(row.ineligible_reason or ""),
        "created_at": u.created_at,
    }


@router.get(
    "/dashboard",
    response_model=PlatformStatsResponse,
    responses=AUTH_ERRORS,
    summary="Platform numbers (FR-30)",
    description="Total / verified / unverified users, users eligible for a pay-in, total confirmed salary (live "
    "salary and admin test pay-ins counted separately), pending payments, split runs and transfers by status.",
)
def admin_dashboard(current: CurrentAdmin, db: DbSession) -> PlatformStatsResponse:
    s = admin_views.platform_stats(db)
    return PlatformStatsResponse(
        total_users=s.total_users,
        verified_users=s.verified_users,
        unverified_users=s.unverified_users,
        users_by_kyc_status=s.users_by_kyc_status,
        users_with_salary_account=s.users_with_salary_account,
        eligible_for_payin=s.eligible_for_payin,
        live_salary_confirmed=_money(s.live_salary_confirmed_kobo),
        live_salary_payments=s.live_salary_payments,
        test_payins_confirmed=_money(s.test_payins_confirmed_kobo),
        test_payins=s.test_payins,
        payments_pending=s.payments_pending,
        split_runs_by_status=s.split_runs_by_status,
        transfers_by_status=s.transfers_by_status,
        transfers_needing_review=s.transfers_needing_review,
    )


@router.get(
    "/users",
    response_model=AdminUserListResponse,
    responses=AUTH_ERRORS,
    summary="Registered users (FR-30)",
    description="Newest first. `q` searches email, name and id; filter by `kyc_status` and `eligible_for_payin`. "
    "Each row says whether an admin pay-in is allowed and, if not, why.",
)
def admin_list_users(
    current: CurrentAdmin,
    db: DbSession,
    page: Page,
    q: Annotated[str | None, Query(min_length=2, max_length=100)] = None,
    kyc_status: Annotated[KycStatus | None, Query()] = None,
    eligible_for_payin: Annotated[bool | None, Query()] = None,
) -> AdminUserListResponse:
    rows, total = admin_views.list_users(
        db, q=q, kyc_status=kyc_status, eligible=eligible_for_payin, limit=page.limit, offset=page.offset
    )
    return AdminUserListResponse(
        data=[AdminUserSummary(**_summary_fields_of(r)) for r in rows],
        pagination=Pagination(limit=page.limit, offset=page.offset, total=total),
    )


@router.get(
    "/users/{user_id}",
    response_model=AdminUserDetail,
    responses={**AUTH_ERRORS, **E404},
    summary="One user in full (FR-30, FR-31)",
    description="Profile (phone partly masked), verification status, salary account (number masked), balances, "
    "salary transactions, wallets and beneficiaries each with its split rule and recent results, all rules, and "
    "split runs. Opening this is recorded in the audit log (`admin.user_viewed`).",
)
def admin_get_user(user_id: uuid.UUID, current: CurrentAdmin, db: DbSession, ctx: Ctx) -> AdminUserDetail:
    d = admin_views.user_detail(db, ctx, current.account.id, user_id)
    row = admin_views.UserRow(d.user, d.salary_account, d.ineligible_reason)
    v = d.latest_verification
    return AdminUserDetail(
        **_summary_fields_of(row),
        country=d.user.country,
        phone_masked=admin_views.mask_phone(d.user.phone_e164),
        expected_salary_day=d.user.expected_salary_day,
        last_login_at=d.user.last_login_at,
        latest_verification=AdminVerificationView(
            provider=v.provider,
            state=v.state,
            decline_reason=v.decline_reason,
            created_at=v.created_at,
            decided_at=v.decided_at,
        )
        if v
        else None,
        salary_account=_account_view(d.salary_account),
        salary_balance=_money(d.salary_kobo),
        wallets_total=_money(d.wallets_total_kobo),
        in_transit=_money(d.in_transit_kobo),
        salary_payments=[payment_response(p) for p in d.payments],
        destinations=[
            AdminDestinationResponse(
                kind=x.kind,
                id=x.id,
                name=x.name,
                category=x.category,
                detail=x.detail,
                balance=_money(x.balance_kobo) if x.balance_kobo is not None else None,
                deleted=x.deleted,
                rule=_rule(x.rule) if x.rule else None,
                recent_runs=[
                    RuleRunResponse(
                        split_execution_id=r.execution_id,
                        salary_payment_id=r.salary_payment_id,
                        trigger=r.trigger,
                        status=r.status,
                        requested=_money(r.requested_kobo),
                        allocated=_money(r.allocated_kobo),
                        skip_reason=r.skip_reason,
                        transfer_status=r.transfer_status,
                        created_at=r.created_at,
                    )
                    for r in x.recent_runs
                ],
            )
            for x in d.destinations
        ],
        split_rules=[_rule(r) for r in d.rules],
        split_executions=[ExecutionSummary(**_summary_fields(e)) for e in d.executions],
    )


@router.get(
    "/users/{user_id}/payin-preview",
    response_model=PayinPreviewResponse,
    responses={**AUTH_ERRORS, **E404},
    summary="Review a user before a pay-in (FR-32)",
    description="Eligibility (and why not), the salary account, active rules in run order, the pay-in limit, and "
    "with `amount_kobo` the split the pay-in would produce (same planner as the real split; nothing moves).",
)
def admin_payin_preview(
    user_id: uuid.UUID,
    current: CurrentAdmin,
    db: DbSession,
    amount_kobo: Annotated[int | None, Query(gt=0, le=10_000_000_000)] = None,
) -> PayinPreviewResponse:
    p = admin_views.payin_preview(db, user_id, amount_kobo)
    plan = p.plan
    return PayinPreviewResponse(
        user_id=p.user.id,
        eligible=p.ineligible_reason is None,
        ineligible_reason=p.ineligible_reason,
        ineligible_message=INELIGIBLE_MESSAGES.get(p.ineligible_reason or ""),
        salary_account=_account_view(p.salary_account),
        active_rules=[_rule(r) for r in p.rules],
        payin_limit=_money(p.payin_limit_kobo),
        amount=_money(amount_kobo) if amount_kobo else None,
        planned_allocations=[_planned(a) for a in plan.allocations] if plan else [],
        planned_remaining=_money(plan.remaining_kobo) if plan else None,
    )


def _transaction_fields(payment: SalaryPayment, email: str | None, split_status: str | None) -> dict:
    return {
        **payment_response(payment).model_dump(),
        "user_email": email or "",
        "test_payin": payment.source == PaymentSource.ADMIN_PAYIN.value,
        "split_status": split_status,
    }


@router.get(
    "/salary-transactions",
    response_model=AdminSalaryTransactionList,
    responses=AUTH_ERRORS,
    summary="All salary transactions (FR-31)",
    description="Every incoming salary payment on the platform, newest first, with its split status. Filter by "
    "`user_id`, `status`, `source` (virtual_account = live salary, admin_payin = sandbox test), `from`/`to` (Lagos "
    "dates) and `q` (reference, provider transaction id or user email). `source=admin_payin` is the history of "
    "admin-initiated runs (FR-32).",
)
def admin_salary_transactions(
    current: CurrentAdmin,
    db: DbSession,
    page: Page,
    user_id: Annotated[uuid.UUID | None, Query()] = None,
    status: Annotated[PaymentStatus | None, Query()] = None,
    source: Annotated[PaymentSource | None, Query()] = None,
    date_from: Annotated[date | None, Query(alias="from")] = None,
    date_to: Annotated[date | None, Query(alias="to")] = None,
    q: Annotated[str | None, Query(min_length=2, max_length=100)] = None,
) -> AdminSalaryTransactionList:
    rows, total = admin_views.list_salary_payments(
        db,
        user_id=user_id,
        status=status,
        source=source,
        date_from=date_from,
        date_to=date_to,
        q=q,
        limit=page.limit,
        offset=page.offset,
    )
    return AdminSalaryTransactionList(
        data=[AdminSalaryTransaction(**_transaction_fields(p, e, s)) for p, e, s in rows],
        pagination=Pagination(limit=page.limit, offset=page.offset, total=total),
    )


@router.get(
    "/salary-transactions/{payment_id}",
    response_model=AdminSalaryTransactionDetail,
    responses={**AUTH_ERRORS, **E404},
    summary="One salary transaction and its split (FR-31, FR-32)",
    description="Provider reference, who started it (admin pay-ins), and the split it produced: each rule's "
    "requested and allocated amount, destination, status, skip reason and transfer status, plus what remained.",
)
def admin_salary_transaction(
    payment_id: uuid.UUID, current: CurrentAdmin, db: DbSession
) -> AdminSalaryTransactionDetail:
    d = admin_views.salary_payment_detail(db, payment_id)
    return AdminSalaryTransactionDetail(
        **_transaction_fields(d.payment, d.user.email, d.execution.status if d.execution else None),
        started_by_admin=d.admin.email if d.admin else None,
        split=ExecutionSummary(**_summary_fields(d.execution)) if d.execution else None,
        allocations=_allocations(db, d.execution.id) if d.execution else [],
    )


@router.patch(
    "/me",
    response_model=AdminResponse,
    responses={**AUTH_ERRORS, 422: {"model": ErrorResponse}},
    summary="Edit my admin profile (FR-33)",
    description="First name, last name, phone. Changes are audited (`admin.profile_updated`, field names only). "
    "Password changes use `POST /v1/admin/auth/password/change` (needs the current password).",
    dependencies=[Depends(RateLimit("admin_profile_update", limit=20, window_seconds=60))],
)
def admin_update_me(body: UpdateAdminProfileRequest, current: CurrentAdmin, db: DbSession, ctx: Ctx) -> AdminResponse:
    changes = body.model_dump(exclude_unset=True)
    admin = admin_views.update_admin_profile(db, ctx, current.account, changes)
    return AdminResponse.model_validate(admin)
