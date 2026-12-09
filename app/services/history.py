"""Transaction history, details, receipts and statements (FR-22, FR-23), stage 9.

Where the rows come from: the LEDGER. Every money movement already is one ledger transaction
with a unique reference (FR-27), so the history can't miss a movement or show one twice, and a
duplicate provider event can't create a duplicate row (it never created a duplicate ledger
transaction). What the ledger doesn't know (a transfer's latest status, the bank, the split
rule) is joined in from the split, payout and salary-payment records.

What a user sees, by ledger kind:
  salary_receipt        -> salary_received      money in   (status: successful)
  wallet_allocation     -> wallet_allocation    internal   (successful)
  wallet_to_salary      -> wallet_to_salary     internal   (successful)
  beneficiary_transfer  -> beneficiary_transfer money out  (transfer status: pending/retrying/successful/failed)
  reversal              -> reversal             money in for a returned transfer (successful)
  transfer_settlement   -> hidden: PaySplit's own bookkeeping between internal accounts.

"Internal" moves (salary account <-> wallets) are never counted as new money in (FR-21).
"""

import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import Select, String, case, cast, func, or_, select
from sqlalchemy.orm import Session, aliased

from app.core.config import get_settings
from app.core.errors import AppError
from app.models.ledger import AccountType, LedgerAccount, LedgerEntry, LedgerTransaction, TransactionKind
from app.models.payout import Payout, PayoutStatus
from app.models.salary import PaymentSource, SalaryPayment
from app.models.split import SplitAllocation
from app.models.wallet import Wallet
from app.schemas.beneficiaries import mask_account_number

CURRENCY = "NGN"
MAX_STATEMENT_DAYS = 366


class TxnType(StrEnum):
    SALARY_RECEIVED = "salary_received"
    WALLET_ALLOCATION = "wallet_allocation"
    BENEFICIARY_TRANSFER = "beneficiary_transfer"
    WALLET_TO_SALARY = "wallet_to_salary"
    REVERSAL = "reversal"


class TxnStatus(StrEnum):
    SUCCESSFUL = "successful"
    PENDING = "pending"  # FR-23: uncertain is shown as pending, never as failed
    RETRYING = "retrying"
    FAILED = "failed"


class Flow(StrEnum):
    IN = "in"  # new money for the user (salary, a returned transfer)
    OUT = "out"  # money leaving PaySplit (a beneficiary transfer)
    INTERNAL = "internal"  # between the user's own salary account and wallets


KIND_TO_TYPE = {
    TransactionKind.SALARY_RECEIPT.value: TxnType.SALARY_RECEIVED,
    TransactionKind.WALLET_ALLOCATION.value: TxnType.WALLET_ALLOCATION,
    TransactionKind.BENEFICIARY_TRANSFER.value: TxnType.BENEFICIARY_TRANSFER,
    TransactionKind.WALLET_TO_SALARY.value: TxnType.WALLET_TO_SALARY,
    TransactionKind.REVERSAL.value: TxnType.REVERSAL,
}
VISIBLE_KINDS = list(KIND_TO_TYPE)

FAILURE_NEXT_STEPS = {
    "transfer_failed": "The bank refused the transfer. Check the beneficiary's details; the money is back in your "
    "salary account.",
    "proxy_not_configured": "PaySplit couldn't reach the payment provider. The money is back in your salary account; "
    "use Run Now to try again later.",
    "kyc_required": "Your verification is no longer approved. Complete verification, then use Run Now.",
}


@dataclass
class Party:
    """One side of a transaction: where money came from or went to."""

    kind: str  # salary_account, wallet, beneficiary, external
    name: str
    id: uuid.UUID | None = None
    detail: str | None = None  # e.g. "Access Bank ******0031" (masked, never the full number)


@dataclass
class TxnView:
    id: uuid.UUID
    reference: str
    type: TxnType
    flow: Flow
    status: TxnStatus
    description: str
    amount_kobo: int
    currency: str
    created_at: datetime
    source: Party
    destination: Party
    wallet_id: uuid.UUID | None = None
    beneficiary_id: uuid.UUID | None = None
    split_execution_id: uuid.UUID | None = None
    split_rule_id: uuid.UUID | None = None
    salary_payment_id: uuid.UUID | None = None
    payout_id: uuid.UUID | None = None
    reverses_transaction_id: uuid.UUID | None = None
    provider_reference: str | None = None
    # Provider fees PaySplit paid (pay-in or transfer fee). The user is charged nothing (fee_kobo = 0).
    fee_kobo: int = 0
    fee_paid_by_paysplit_kobo: int = 0
    failure_reason: str | None = None
    next_step: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def receipt_available(self) -> bool:
        return self.status == TxnStatus.SUCCESSFUL


@dataclass
class Filters:
    type: TxnType | None = None
    status: TxnStatus | None = None
    wallet_id: uuid.UUID | None = None
    beneficiary_id: uuid.UUID | None = None
    date_from: date | None = None  # Lagos dates, inclusive
    date_to: date | None = None
    q: str | None = None


def lagos() -> ZoneInfo:
    return ZoneInfo(get_settings().timezone)


def day_start(day: date) -> datetime:
    return datetime.combine(day, time(0), tzinfo=lagos())


# ---------------------------------------------------------------------------
# The query
# ---------------------------------------------------------------------------

_original = aliased(LedgerTransaction, name="original_txn")
_allocation = aliased(SplitAllocation, name="direct_allocation")
_payout = aliased(Payout, name="direct_payout")

_amount = (
    select(func.coalesce(func.sum(LedgerEntry.amount_kobo), 0))
    .where(LedgerEntry.transaction_id == LedgerTransaction.id, LedgerEntry.direction == "debit")
    .correlate(LedgerTransaction)
    .scalar_subquery()
)

_status = case(
    (
        LedgerTransaction.kind == TransactionKind.BENEFICIARY_TRANSFER.value,
        case(
            (_payout.status == PayoutStatus.SUCCESS.value, TxnStatus.SUCCESSFUL.value),
            (_payout.status == PayoutStatus.FAILED.value, TxnStatus.FAILED.value),
            (_payout.status == PayoutStatus.RETRYING.value, TxnStatus.RETRYING.value),
            else_=TxnStatus.PENDING.value,
        ),
    ),
    else_=TxnStatus.SUCCESSFUL.value,
)


def _detail_text(column: Any, key: str) -> Any:
    return column[key].astext


def _base(user_id: uuid.UUID) -> Select:
    return (
        select(LedgerTransaction, _amount.label("amount"), _status.label("status"))
        .outerjoin(_original, _original.id == LedgerTransaction.reverses_transaction_id)
        .outerjoin(_allocation, _allocation.ledger_transaction_id == LedgerTransaction.id)
        .outerjoin(_payout, _payout.split_allocation_id == _allocation.id)
        .where(LedgerTransaction.user_id == user_id, LedgerTransaction.kind.in_(VISIBLE_KINDS))
    )


def _apply_filters(query: Select, filters: Filters) -> Select:
    kind_for_type = {v: k for k, v in KIND_TO_TYPE.items()}
    if filters.type is not None:
        query = query.where(LedgerTransaction.kind == kind_for_type[filters.type])
    if filters.status is not None:
        query = query.where(_status == filters.status.value)
    if filters.wallet_id is not None:
        wallet = str(filters.wallet_id)
        query = query.where(
            or_(
                _detail_text(LedgerTransaction.details, "wallet_id") == wallet,
                _detail_text(_original.details, "wallet_id") == wallet,
            )
        )
    if filters.beneficiary_id is not None:
        beneficiary = str(filters.beneficiary_id)
        query = query.where(
            or_(
                _detail_text(LedgerTransaction.details, "beneficiary_id") == beneficiary,
                _detail_text(_original.details, "beneficiary_id") == beneficiary,
            )
        )
    if filters.date_from is not None:
        query = query.where(LedgerTransaction.created_at >= day_start(filters.date_from))
    if filters.date_to is not None:
        query = query.where(LedgerTransaction.created_at < day_start(filters.date_to + timedelta(days=1)))
    if filters.q:
        # Escape LIKE wildcards so a search for "100%" means the text "100%", not "anything".
        needle = filters.q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{needle}%"
        query = query.where(
            or_(
                LedgerTransaction.description.ilike(pattern, escape="\\"),
                LedgerTransaction.reference.ilike(pattern, escape="\\"),
                cast(LedgerTransaction.id, String).ilike(pattern, escape="\\"),
            )
        )
    return query


def list_transactions(
    db: Session, user_id: uuid.UUID, filters: Filters, *, limit: int, offset: int
) -> tuple[list[TxnView], int]:
    query = _apply_filters(_base(user_id), filters)
    total = db.scalar(select(func.count()).select_from(query.order_by(None).subquery())) or 0
    rows = db.execute(
        query.order_by(LedgerTransaction.created_at.desc(), LedgerTransaction.id.desc()).limit(limit).offset(offset)
    ).all()
    return build_views(db, [(txn, int(amount), status) for txn, amount, status in rows]), int(total)


def get_transaction(db: Session, user_id: uuid.UUID, transaction_id: uuid.UUID) -> TxnView:
    # Filtering by user_id in the query: someone else's transaction is "not found", like a missing one.
    row = db.execute(_base(user_id).where(LedgerTransaction.id == transaction_id)).one_or_none()
    if row is None:
        raise AppError("not_found", "Transaction not found.", status_code=404)
    txn, amount, status = row
    return build_views(db, [(txn, int(amount), status)])[0]


# ---------------------------------------------------------------------------
# Turning ledger rows into what a person reads
# ---------------------------------------------------------------------------


def _uuid(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value)) if value else None
    except ValueError:
        return None


def build_views(db: Session, rows: list[tuple[LedgerTransaction, int, str]]) -> list[TxnView]:
    """Batch-load the related records for a page of rows (a few queries per page, not per row)."""
    if not rows:
        return []
    txn_ids = [txn.id for txn, _, _ in rows]
    originals = {
        t.id: t
        for t in db.scalars(
            select(LedgerTransaction).where(
                LedgerTransaction.id.in_([t.reverses_transaction_id for t, _, _ in rows if t.reverses_transaction_id])
            )
        ).all()
    }
    allocation_txn_ids = txn_ids + list(originals)
    allocations = {
        a.ledger_transaction_id: a
        for a in db.scalars(
            select(SplitAllocation).where(SplitAllocation.ledger_transaction_id.in_(allocation_txn_ids))
        ).all()
    }
    payouts = {
        p.split_allocation_id: p
        for p in db.scalars(
            select(Payout).where(Payout.split_allocation_id.in_([a.id for a in allocations.values()]))
        ).all()
    }
    payments = {
        p.ledger_transaction_id: p
        for p in db.scalars(select(SalaryPayment).where(SalaryPayment.ledger_transaction_id.in_(txn_ids))).all()
    }
    wallet_ids = {_uuid(t.details.get("wallet_id")) for t, _, _ in rows} | {
        _uuid(o.details.get("wallet_id")) for o in originals.values()
    }
    wallets = {w.id: w for w in db.scalars(select(Wallet).where(Wallet.id.in_([w for w in wallet_ids if w]))).all()}

    views = []
    for txn, amount, status in rows:
        views.append(_view(txn, amount, TxnStatus(status), originals, allocations, payouts, payments, wallets))
    return views


SALARY_ACCOUNT = Party(kind="salary_account", name="Salary account")


def _wallet_party(wallets: dict[uuid.UUID, Wallet], wallet_id: uuid.UUID | None, fallback: str) -> Party:
    wallet = wallets.get(wallet_id) if wallet_id else None
    name = wallet.name if wallet else fallback
    return Party(kind="wallet", name=name, id=wallet_id, detail="deleted" if wallet and wallet.is_deleted else None)


def _beneficiary_party(payout: Payout | None, allocation: SplitAllocation | None) -> Party:
    if payout is not None:
        return Party(
            kind="beneficiary",
            name=payout.destination_name,
            id=payout.beneficiary_id,
            detail=f"{payout.bank_name} {mask_account_number(payout.account_number)}",
        )
    name = allocation.destination_name if allocation else "Beneficiary"
    return Party(kind="beneficiary", name=name, id=allocation.beneficiary_id if allocation else None)


def _view(
    txn: LedgerTransaction,
    amount: int,
    status: TxnStatus,
    originals: dict[uuid.UUID, LedgerTransaction],
    allocations: dict[uuid.UUID, SplitAllocation],
    payouts: dict[uuid.UUID, Payout],
    payments: dict[uuid.UUID, SalaryPayment],
    wallets: dict[uuid.UUID, Wallet],
) -> TxnView:
    kind = txn.kind
    original = originals.get(txn.reverses_transaction_id) if txn.reverses_transaction_id else None
    allocation = allocations.get(txn.id) or (allocations.get(original.id) if original else None)
    payout = payouts.get(allocation.id) if allocation else None
    details = original.details if original is not None else txn.details
    view = TxnView(
        id=txn.id,
        reference=txn.reference,
        type=KIND_TO_TYPE[kind],
        flow=Flow.INTERNAL,
        status=status,
        description=txn.description,
        amount_kobo=amount,
        currency=CURRENCY,
        created_at=txn.created_at,
        source=SALARY_ACCOUNT,
        destination=SALARY_ACCOUNT,
        wallet_id=_uuid(details.get("wallet_id")),
        beneficiary_id=_uuid(details.get("beneficiary_id")),
        split_execution_id=_uuid(details.get("split_execution_id"))
        or (allocation.execution_id if allocation else None),
        split_rule_id=_uuid(details.get("split_rule_id")) or (allocation.split_rule_id if allocation else None),
        payout_id=payout.id if payout else None,
        reverses_transaction_id=txn.reverses_transaction_id,
    )
    if kind == TransactionKind.SALARY_RECEIPT.value:
        payment = payments.get(txn.id)
        admin = payment is not None and payment.source == PaymentSource.ADMIN_PAYIN.value
        view.flow = Flow.IN
        view.source = Party(kind="external", name="Admin test pay-in" if admin else "Salary payment")
        view.salary_payment_id = payment.id if payment else None
        view.provider_reference = payment.provider_transaction_id if payment else None
        view.fee_paid_by_paysplit_kobo = payment.fee_kobo if payment else 0
        if admin:
            view.extra["test_payin"] = True  # FR-32: never presented as a live customer salary
    elif kind == TransactionKind.WALLET_ALLOCATION.value:
        view.destination = _wallet_party(wallets, view.wallet_id, "Wallet")
    elif kind == TransactionKind.WALLET_TO_SALARY.value:
        view.source = _wallet_party(wallets, view.wallet_id, "Wallet")
    elif kind == TransactionKind.BENEFICIARY_TRANSFER.value:
        view.flow = Flow.OUT
        view.destination = _beneficiary_party(payout, allocation)
        if payout is not None:
            view.provider_reference = payout.provider_transfer_id
            view.fee_paid_by_paysplit_kobo = payout.fee_kobo or 0
            view.extra["attempts"] = payout.attempt_count
            view.extra["transfer_reference"] = payout.current_reference
            if status == TxnStatus.FAILED:
                view.failure_reason = payout.last_error_code
                view.next_step = FAILURE_NEXT_STEPS.get(
                    payout.last_error_code or "", "The money is back in your salary account. You can use Run Now."
                )
            elif status in (TxnStatus.PENDING, TxnStatus.RETRYING):
                view.next_step = "Waiting for the bank to confirm. This is not a failure; nothing needs doing."
    elif kind == TransactionKind.REVERSAL.value:
        if original is not None and original.kind == TransactionKind.BENEFICIARY_TRANSFER.value:
            view.flow = Flow.IN
            view.source = _beneficiary_party(payout, allocation)
            view.extra["returned_transfer"] = True
        elif original is not None and original.kind == TransactionKind.WALLET_ALLOCATION.value:
            view.source = _wallet_party(wallets, view.wallet_id, "Wallet")
    return view


# ---------------------------------------------------------------------------
# Statements (FR-22, FR-23): one account, a date range, a running balance
# ---------------------------------------------------------------------------


@dataclass
class StatementLine:
    txn: TxnView
    money_in_kobo: int
    money_out_kobo: int
    balance_kobo: int


@dataclass
class Statement:
    account_label: str
    account_kind: str  # salary_account or wallet
    date_from: date
    date_to: date
    opening_kobo: int
    closing_kobo: int
    total_in_kobo: int
    total_out_kobo: int
    lines: list[StatementLine]
    generated_at: datetime
    currency: str = CURRENCY

    @property
    def reconciles(self) -> bool:
        return self.opening_kobo + self.total_in_kobo - self.total_out_kobo == self.closing_kobo


def _statement_account(db: Session, user_id: uuid.UUID, wallet_id: uuid.UUID | None) -> tuple[LedgerAccount, str]:
    if wallet_id is None:
        account = db.scalars(
            select(LedgerAccount).where(
                LedgerAccount.user_id == user_id, LedgerAccount.type == AccountType.USER_SALARY.value
            )
        ).one_or_none()
        return account, "Salary account"  # type: ignore[return-value]
    wallet = db.scalars(select(Wallet).where(Wallet.id == wallet_id, Wallet.user_id == user_id)).one_or_none()
    if wallet is None:
        raise AppError("not_found", "Wallet not found.", status_code=404)
    account = db.scalars(select(LedgerAccount).where(LedgerAccount.wallet_id == wallet.id)).one_or_none()
    return account, f"Wallet: {wallet.name}"  # type: ignore[return-value]


def statement(
    db: Session, user_id: uuid.UUID, *, date_from: date, date_to: date, wallet_id: uuid.UUID | None, now: datetime
) -> Statement:
    if date_to < date_from:
        raise AppError("invalid_period", "`to` must be on or after `from`.", status_code=422)
    if (date_to - date_from).days >= MAX_STATEMENT_DAYS:
        raise AppError("period_too_long", "A statement can cover at most 366 days.", status_code=422)
    account, label = _statement_account(db, user_id, wallet_id)
    start, end = day_start(date_from), day_start(date_to + timedelta(days=1))
    kind = "wallet" if wallet_id else "salary_account"
    if account is None:  # no money has ever moved: an empty statement, still a valid one
        return Statement(label, kind, date_from, date_to, 0, 0, 0, 0, [], now)

    increases = LedgerEntry.direction == LedgerAccount.normal_side
    opening = int(
        db.scalar(
            select(
                func.coalesce(func.sum(case((increases, LedgerEntry.amount_kobo), else_=-LedgerEntry.amount_kobo)), 0)
            )
            .join(LedgerAccount, LedgerAccount.id == LedgerEntry.account_id)
            .where(LedgerEntry.account_id == account.id, LedgerEntry.created_at < start)
        )
        or 0
    )
    entries = db.execute(
        select(LedgerEntry.transaction_id, increases, LedgerEntry.amount_kobo)
        .join(LedgerAccount, LedgerAccount.id == LedgerEntry.account_id)
        .where(LedgerEntry.account_id == account.id, LedgerEntry.created_at >= start, LedgerEntry.created_at < end)
        .order_by(LedgerEntry.created_at, LedgerEntry.id)
    ).all()
    txn_rows = {
        txn.id: (txn, int(amount), status)
        for txn, amount, status in db.execute(
            _base(user_id).where(LedgerTransaction.id.in_([e.transaction_id for e in entries]))
        ).all()
    }
    views = {v.id: v for v in build_views(db, list(txn_rows.values()))}

    balance, total_in, total_out, lines = opening, 0, 0, []
    for transaction_id, is_increase, amount in entries:
        view = views.get(transaction_id)
        if view is None:  # not a user-visible kind (never happens for user accounts today)
            continue
        money_in, money_out = (amount, 0) if is_increase else (0, amount)
        balance += money_in - money_out
        total_in, total_out = total_in + money_in, total_out + money_out
        # On a statement the amount is what moved on THIS account (a pay-in's net vs gross is irrelevant here).
        lines.append(StatementLine(view, money_in, money_out, balance))
    return Statement(label, kind, date_from, date_to, opening, balance, total_in, total_out, lines, now)


def dashboard_recent(db: Session, user_id: uuid.UUID, limit: int = 5) -> list[TxnView]:
    rows, _ = list_transactions(db, user_id, Filters(), limit=limit, offset=0)
    return rows


def in_transit_kobo(db: Session, user_id: uuid.UUID) -> int:
    """Money set aside for beneficiary transfers that aren't confirmed yet (shown separately, never as sent)."""
    return int(
        db.scalar(
            select(func.coalesce(func.sum(Payout.amount_kobo), 0)).where(
                Payout.user_id == user_id,
                Payout.status.in_([PayoutStatus.PENDING.value, PayoutStatus.RETRYING.value]),
            )
        )
        or 0
    )
