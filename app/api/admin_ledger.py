"""Admin ledger integrity check (/v1/admin/ledger/integrity).

Re-adds the whole ledger and reports whether it reconciles: every transaction
balances, total debits = total credits, no user balance below zero, and what
PaySplit owes users equals the cash it should hold at the provider. Stage 8's
scheduler will run the same check (app/services/ledger.check_integrity) and
alert on a mismatch.
"""

from fastapi import APIRouter

from app.api.auth import E401, E403
from app.api.deps import Ctx, CurrentAdmin, DbSession
from app.db.base import utcnow
from app.schemas.common import Money
from app.schemas.ledger import LedgerIntegrityResponse
from app.services import audit, ledger

router = APIRouter(prefix="/v1/admin/ledger", tags=["Admin ledger"])


@router.get(
    "/integrity",
    response_model=LedgerIntegrityResponse,
    responses={**E401, **E403},
    summary="Check the ledger reconciles (FR-27)",
)
def ledger_integrity(current: CurrentAdmin, db: DbSession, ctx: Ctx) -> LedgerIntegrityResponse:
    report = ledger.check_integrity(db)
    currency = ledger.DEFAULT_CURRENCY
    audit.record(
        db,
        ctx,
        "admin.ledger_integrity_checked",
        actor_type="admin",
        actor_id=current.account.id,
        details={"ok": report.ok, "transactions_checked": report.transactions_checked},
    )
    db.commit()
    return LedgerIntegrityResponse(
        ok=report.ok,
        checked_at=utcnow(),
        transactions_checked=report.transactions_checked,
        total_debits=Money.of(report.total_debits_kobo, currency),
        total_credits=Money.of(report.total_credits_kobo, currency),
        unbalanced_transaction_ids=report.unbalanced_transaction_ids,
        negative_account_ids=report.negative_account_ids,
        provider_cash=Money.of(report.provider_cash_kobo, currency),
        provider_fees=Money.of(report.provider_fees_kobo, currency),
        owed_to_users=Money.of(report.liabilities_kobo, currency),
    )
