"""Dashboard, balances and data export (FR-21, Scope data export), stage 9."""

import json

from fastapi import APIRouter, Depends, Response

from app.api.auth import E401, E403
from app.api.deps import Ctx, CurrentUser, DbSession
from app.api.salary import account_response
from app.api.splits import _summary_fields as execution_fields
from app.api.wallets import _summary_fields as wallet_fields
from app.core.errors import ErrorResponse
from app.core.rate_limit import RateLimit
from app.db.base import utcnow
from app.schemas.common import Money
from app.schemas.history import (
    BalancesResponse,
    DashboardResponse,
    DataExportRequest,
    PeriodResponse,
    PromptResponse,
    TransactionSummary,
)
from app.schemas.splits import ExecutionSummary
from app.schemas.wallets import WalletSummary
from app.services import dashboard, data_export, summaries

router = APIRouter(prefix="/v1", tags=["Dashboard"])
AUTH_ERRORS = {**E401, **E403}
CURRENCY = "NGN"


def _balances(b: dashboard.Balances) -> BalancesResponse:
    m = lambda kobo: Money.of(kobo, CURRENCY)  # noqa: E731
    return BalancesResponse(
        salary_account=m(b.salary_kobo),
        available_for_run_now=m(b.available_for_run_now_kobo),
        wallets_total=m(b.wallets_total_kobo),
        in_transit=m(b.in_transit_kobo),
        total=m(b.total_kobo),
        wallets=[WalletSummary(**wallet_fields(v)) for v in b.wallets],
    )


@router.get(
    "/balances",
    response_model=BalancesResponse,
    responses=AUTH_ERRORS,
    summary="Your balances",
    description="Calculated from the ledger every time. Money set aside for unconfirmed transfers is shown as "
    "`in_transit`, never as sent.",
)
def get_balances(current: CurrentUser, db: DbSession) -> BalancesResponse:
    return _balances(dashboard.balances(db, current.account.id))


@router.get(
    "/dashboard",
    response_model=DashboardResponse,
    responses=AUTH_ERRORS,
    summary="Dashboard summary (FR-21)",
    description="Everything for the home screen in one call: salary account details (copyable), balances, this "
    "month's salary received / allocated / sent (internal wallet moves are never counted as income), the next "
    "EXPECTED salary date (an estimate), recent splits and transactions, unread notifications, setup prompts and "
    "whether Run Now is available.",
)
def get_dashboard(current: CurrentUser, db: DbSession) -> DashboardResponse:
    now = utcnow()
    d = dashboard.build(db, current.account, now)
    m = lambda kobo: Money.of(kobo, CURRENCY)  # noqa: E731
    month = d.month
    label = summaries.month_label(month.month) + ("" if month.complete else " (so far)")
    return DashboardResponse(
        first_name=d.user.first_name,
        verification_status=d.user.kyc_status,
        salary_account=account_response(d.salary_account),
        balances=_balances(d.balances),
        this_month=PeriodResponse(
            label=label,
            month=month.month,
            salary_received=m(month.salary_received_kobo),
            allocated_to_wallets=m(month.allocated_to_wallets_kobo),
            sent_to_beneficiaries=m(month.transfers_succeeded_kobo),
            returned_from_failed_transfers=m(month.returned_from_failed_transfers_kobo),
            split_runs=sum(month.split_runs.values()),
        ),
        salary_remaining_in_account=m(d.balances.salary_kobo),
        next_expected_salary_date=d.next_expected_salary_date,
        next_expected_split_date=d.next_expected_salary_date,
        active_rules=d.active_rules,
        recent_splits=[ExecutionSummary(**execution_fields(e)) for e in d.recent_splits],
        recent_transactions=[TransactionSummary(**TransactionSummary.fields_of(v)) for v in d.recent_transactions],
        unread_notifications=d.unread_notifications,
        prompts=[PromptResponse(code=p.code, message=p.message, action=p.action) for p in d.prompts],
        run_now_available=d.run_now_available,
        run_now_reason=d.run_now_reason,
    )


@router.post(
    "/me/export",
    responses={
        **AUTH_ERRORS,
        403: {"model": ErrorResponse, "description": "Wrong password"},
        429: {"model": ErrorResponse},
        200: {"content": {"application/json": {}}, "description": "Your data as a JSON file download"},
    },
    response_class=Response,
    summary="Download all your data (data export)",
    description="Re-enter your password. Returns one JSON file with your profile, verification history (never "
    "BVN/NIN), salary account, wallets, beneficiaries, rules, payments, splits, transfers, transactions, "
    "notifications, sessions and your activity log. Limited to 3 an hour and recorded in the audit log.",
    dependencies=[Depends(RateLimit("data_export", limit=3, window_seconds=3600))],
)
def export_my_data(body: DataExportRequest, current: CurrentUser, db: DbSession, ctx: Ctx) -> Response:
    document = data_export.export(db, ctx, current.account, body.password)
    stamp = utcnow().strftime("%Y%m%d")
    return Response(
        json.dumps(document, indent=2, ensure_ascii=False),
        media_type="application/json",
        headers={
            "Content-Disposition": f'attachment; filename="paysplit-data-{stamp}.json"',
            "Cache-Control": "no-store",  # personal data: browsers and proxies must not keep a copy
        },
    )
