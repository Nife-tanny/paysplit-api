"""The ledger service: the ONLY code that writes money movements.

Every later stage (salary pay-ins, the split engine, payouts, reversals) calls
post_transaction() or one of the small "recipes" at the bottom of this file.
Nothing else inserts into ledger_transactions or ledger_entries.

How one posting stays correct, even when many requests arrive at once:

1. Validate the lines: at least two, every amount a positive whole number of
   kobo, one currency, debits == credits.
2. Lock the accounts involved (SELECT ... FOR UPDATE), always in the same order
   (by id), so two postings on the same accounts wait for each other instead of
   both reading the same balance. Same order = no deadlocks.
3. If a transaction with this reference already exists, return it instead of
   posting again (idempotency). A different movement reusing the reference is
   refused.
4. Check no account would go below zero, and no account is closed.
5. Insert the transaction and its entries.

The caller commits. That lets a business record (e.g. a split run) and its
ledger posting be saved in ONE database transaction: both or neither.

This module never imports provider code: it only knows accounts and amounts.
"""

import uuid
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, aliased

from app.core.errors import AppError
from app.models.ledger import AccountType, LedgerAccount, LedgerEntry, LedgerTransaction, Side, TransactionKind
from app.models.wallet import Wallet

DEFAULT_CURRENCY = "NGN"


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class InvalidPosting(ValueError):  # noqa: N818 - reads better at call sites than InvalidPostingError
    """A programming error: the lines given can't form a valid transaction. Never shown to users as-is."""


class InsufficientFunds(AppError):  # noqa: N818
    def __init__(self, account: LedgerAccount, requested_kobo: int, available_kobo: int):
        super().__init__(
            "insufficient_funds",
            "Not enough funds for this movement.",
            status_code=409,
            details={
                "account_type": account.type,
                "requested_kobo": requested_kobo,
                "available_kobo": available_kobo,
                "currency": account.currency,
            },
        )
        self.account_id = account.id
        self.requested_kobo = requested_kobo
        self.available_kobo = available_kobo


class AccountClosed(AppError):  # noqa: N818
    def __init__(self, account: LedgerAccount):
        super().__init__("account_closed", "This account is closed and can't receive or send money.", 409)
        self.account_id = account.id


class ReferenceConflict(AppError):  # noqa: N818
    def __init__(self, reference: str):
        super().__init__(
            "reference_conflict",
            "This reference was already used for a different movement.",
            status_code=409,
            details={"reference": reference},
        )


class AlreadyReversed(AppError):  # noqa: N818
    def __init__(self, transaction_id: uuid.UUID):
        super().__init__(
            "already_reversed",
            "This transaction has already been reversed.",
            409,
            {"transaction_id": str(transaction_id)},
        )


# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------


def _get_or_create(db: Session, values: dict[str, Any], index_elements: list[str], where: Any) -> LedgerAccount:
    """INSERT ... ON CONFLICT DO NOTHING, then SELECT. Safe when two requests create the same account at once."""
    db.execute(
        insert(LedgerAccount)
        .values(id=uuid.uuid4(), **values)
        .on_conflict_do_nothing(index_elements=index_elements, index_where=where)
    )
    filters = [getattr(LedgerAccount, column) == values[column] for column in index_elements]
    return db.scalars(select(LedgerAccount).where(*filters, where)).one()


def get_system_account(db: Session, account_type: AccountType, currency: str = DEFAULT_CURRENCY) -> LedgerAccount:
    if not account_type.is_system:
        raise InvalidPosting(f"{account_type} is not a system account")
    return _get_or_create(
        db,
        {"type": account_type.value, "normal_side": account_type.normal_side.value, "currency": currency},
        ["type", "currency"],
        LedgerAccount.user_id.is_(None),
    )


def get_salary_account(db: Session, user_id: uuid.UUID, currency: str = DEFAULT_CURRENCY) -> LedgerAccount:
    """The ledger side of the user's salary account. Created on first use."""
    account_type = AccountType.USER_SALARY
    return _get_or_create(
        db,
        {
            "type": account_type.value,
            "normal_side": account_type.normal_side.value,
            "currency": currency,
            "user_id": user_id,
        },
        ["user_id", "currency"],
        LedgerAccount.type == account_type.value,
    )


def open_wallet_account(db: Session, wallet: Wallet) -> LedgerAccount:
    """Called once, in the same database transaction that creates the wallet."""
    account = LedgerAccount(
        type=AccountType.USER_WALLET.value,
        normal_side=AccountType.USER_WALLET.normal_side.value,
        currency=wallet.currency,
        user_id=wallet.user_id,
        wallet_id=wallet.id,
    )
    db.add(account)
    db.flush()
    return account


def get_wallet_account(db: Session, wallet_id: uuid.UUID) -> LedgerAccount:
    return db.scalars(select(LedgerAccount).where(LedgerAccount.wallet_id == wallet_id)).one()


def lock_accounts(db: Session, account_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, LedgerAccount]:
    """Lock account rows until the caller commits or rolls back.

    Always in id order: if request A locks (X, Y) and request B locks (Y, X), they'd wait
    for each other forever (a deadlock). Sorting means both lock X first.
    populate_existing() re-reads the row, so we see a `closed_at` set by another request.
    """
    ids = sorted(set(account_ids))
    rows = db.scalars(
        select(LedgerAccount)
        .where(LedgerAccount.id.in_(ids))
        .order_by(LedgerAccount.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    if len(rows) != len(ids):
        raise InvalidPosting("unknown ledger account")
    return {row.id: row for row in rows}


# ---------------------------------------------------------------------------
# Balances (always calculated from entries, never stored)
# ---------------------------------------------------------------------------


def _signed_amount() -> Any:
    """+amount when the entry is on the account's normal side, -amount otherwise."""
    return case(
        (LedgerEntry.direction == LedgerAccount.normal_side, LedgerEntry.amount_kobo),
        else_=-LedgerEntry.amount_kobo,
    )


def balances(db: Session, account_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, int]:
    """Current balance of each account, in kobo. Accounts with no entries have 0."""
    if not account_ids:
        return {}
    rows = db.execute(
        select(LedgerEntry.account_id, func.coalesce(func.sum(_signed_amount()), 0))
        .join(LedgerAccount, LedgerAccount.id == LedgerEntry.account_id)
        .where(LedgerEntry.account_id.in_(account_ids))
        .group_by(LedgerEntry.account_id)
    ).all()
    found = {account_id: int(total) for account_id, total in rows}
    return {account_id: found.get(account_id, 0) for account_id in account_ids}


def balance(db: Session, account_id: uuid.UUID) -> int:
    return balances(db, [account_id])[account_id]


def totals_by_kind(db: Session, account_id: uuid.UUID) -> dict[tuple[str, str], int]:
    """Sum of an account's entries grouped by (kind, direction).

    A reversal is counted under the kind it reverses, so "total allocated" goes down
    when an allocation is reversed, instead of the reversal being invisible.
    """
    original = aliased(LedgerTransaction)
    effective_kind = func.coalesce(original.kind, LedgerTransaction.kind)
    rows = db.execute(
        select(effective_kind, LedgerEntry.direction, func.sum(LedgerEntry.amount_kobo))
        .join(LedgerTransaction, LedgerTransaction.id == LedgerEntry.transaction_id)
        .outerjoin(original, original.id == LedgerTransaction.reverses_transaction_id)
        .where(LedgerEntry.account_id == account_id)
        .group_by(effective_kind, LedgerEntry.direction)
    ).all()
    return {(kind, direction): int(total) for kind, direction, total in rows}


def balances_at(db: Session, account_ids: Sequence[uuid.UUID], at: datetime) -> dict[uuid.UUID, int]:
    """Balance of each account just before `at` (entries created before it). Used for statements and
    monthly summaries: opening balance = balance at the period start, closing = at the period end."""
    if not account_ids:
        return {}
    rows = db.execute(
        select(LedgerEntry.account_id, func.coalesce(func.sum(_signed_amount()), 0))
        .join(LedgerAccount, LedgerAccount.id == LedgerEntry.account_id)
        .where(LedgerEntry.account_id.in_(account_ids), LedgerEntry.created_at < at)
        .group_by(LedgerEntry.account_id)
    ).all()
    found = {account_id: int(total) for account_id, total in rows}
    return {account_id: found.get(account_id, 0) for account_id in account_ids}


def period_movements(
    db: Session, account_ids: Sequence[uuid.UUID], start: datetime, end: datetime
) -> dict[tuple[str, str], int]:
    """Signed movements on these accounts in [start, end), grouped by (kind, "in"/"out").

    Like totals_by_kind, a reversal is counted under the kind it reverses (in the opposite
    direction), so "allocated to wallets" goes down when an allocation is reversed.
    opening + sum(in) - sum(out) == closing, always: tests check it.
    """
    if not account_ids:
        return {}
    original = aliased(LedgerTransaction)
    effective_kind = func.coalesce(original.kind, LedgerTransaction.kind)
    # On the account's normal side = the balance goes up ("in"); otherwise it goes down ("out").
    increases = LedgerEntry.direction == LedgerAccount.normal_side
    rows = db.execute(
        select(effective_kind, increases, func.sum(LedgerEntry.amount_kobo))
        .select_from(LedgerEntry)
        .join(LedgerAccount, LedgerAccount.id == LedgerEntry.account_id)
        .join(LedgerTransaction, LedgerTransaction.id == LedgerEntry.transaction_id)
        .outerjoin(original, original.id == LedgerTransaction.reverses_transaction_id)
        .where(LedgerEntry.account_id.in_(account_ids), LedgerEntry.created_at >= start, LedgerEntry.created_at < end)
        .group_by(effective_kind, increases)
    ).all()
    return {(kind, "in" if increases else "out"): int(total) for kind, increases, total in rows}


# ---------------------------------------------------------------------------
# Posting
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Line:
    """One line of a transaction: move `amount_kobo` on `account` as a debit or credit."""

    account: LedgerAccount
    direction: Side
    amount_kobo: int


@dataclass(frozen=True)
class PostResult:
    transaction: LedgerTransaction
    created: bool  # False when the reference already existed (an idempotent repeat)


def _validate(lines: Sequence[Line]) -> str:
    if len(lines) < 2:
        raise InvalidPosting("a transaction needs at least two lines")
    for line in lines:
        # bool is a subclass of int in Python; True must not count as 1 kobo.
        if not isinstance(line.amount_kobo, int) or isinstance(line.amount_kobo, bool):
            raise InvalidPosting("amounts must be whole numbers of kobo (int), never floats")
        if line.amount_kobo <= 0:
            raise InvalidPosting("amounts must be positive; the direction says which way money moves")
    currencies = {line.account.currency for line in lines}
    if len(currencies) != 1:
        raise InvalidPosting("all lines of a transaction must use one currency")
    debits = sum(line.amount_kobo for line in lines if line.direction is Side.DEBIT)
    credits = sum(line.amount_kobo for line in lines if line.direction is Side.CREDIT)
    if debits != credits:
        raise InvalidPosting(f"unbalanced transaction: debits {debits} != credits {credits}")
    return currencies.pop()


def _signature(rows: Iterable[tuple[uuid.UUID, str, int]]) -> list[tuple[str, str, int]]:
    """Order-independent fingerprint of a transaction's lines, to compare an idempotent repeat."""
    return sorted((str(account_id), direction, amount) for account_id, direction, amount in rows)


def _existing(db: Session, reference: str) -> LedgerTransaction | None:
    return db.scalars(select(LedgerTransaction).where(LedgerTransaction.reference == reference)).one_or_none()


def _same_movement(db: Session, existing: LedgerTransaction, kind: TransactionKind, lines: Sequence[Line]) -> bool:
    stored = db.execute(
        select(LedgerEntry.account_id, LedgerEntry.direction, LedgerEntry.amount_kobo).where(
            LedgerEntry.transaction_id == existing.id
        )
    ).all()
    wanted = [(line.account.id, line.direction.value, line.amount_kobo) for line in lines]
    return existing.kind == kind.value and _signature(stored) == _signature(wanted)


def post_transaction(
    db: Session,
    *,
    reference: str,
    kind: TransactionKind,
    lines: Sequence[Line],
    description: str,
    user_id: uuid.UUID | None = None,
    details: dict[str, Any] | None = None,
    reverses_transaction_id: uuid.UUID | None = None,
) -> PostResult:
    """Record one balanced money movement. See the module docstring for the steps. Caller commits."""
    currency = _validate(lines)
    if not reference:
        raise InvalidPosting("a reference is required")

    accounts = lock_accounts(db, (line.account.id for line in lines))

    # Idempotency: the same reference means "this movement", recorded at most once.
    existing = _existing(db, reference)
    if existing is not None:
        if not _same_movement(db, existing, kind, lines):
            raise ReferenceConflict(reference)
        return PostResult(existing, created=False)

    # Effect of this transaction on each account's balance (+ grows it, - shrinks it).
    effect: dict[uuid.UUID, int] = defaultdict(int)
    for line in lines:
        account = accounts[line.account.id]
        effect[account.id] += line.amount_kobo if line.direction.value == account.normal_side else -line.amount_kobo

    current = balances(db, list(accounts))
    for account_id, account in accounts.items():
        if account.closed_at is not None:
            raise AccountClosed(account)
        if not account.allow_negative and current[account_id] + effect[account_id] < 0:
            raise InsufficientFunds(account, requested_kobo=-effect[account_id], available_kobo=current[account_id])

    # ON CONFLICT DO NOTHING is a second safety net for a race the lock can't see (two
    # postings with the same reference but DIFFERENT accounts). The UNIQUE index decides.
    transaction_id = db.execute(
        insert(LedgerTransaction)
        .values(
            id=uuid.uuid4(),
            reference=reference,
            kind=kind.value,
            user_id=user_id,
            description=description,
            details=details or {},
            reverses_transaction_id=reverses_transaction_id,
        )
        .on_conflict_do_nothing(index_elements=["reference"])
        .returning(LedgerTransaction.id)
    ).scalar_one_or_none()
    if transaction_id is None:
        raced = _existing(db, reference)
        if raced is None or not _same_movement(db, raced, kind, lines):
            raise ReferenceConflict(reference)
        return PostResult(raced, created=False)

    db.add_all(
        LedgerEntry(
            transaction_id=transaction_id,
            account_id=line.account.id,
            currency=currency,
            direction=line.direction.value,
            amount_kobo=line.amount_kobo,
        )
        for line in lines
    )
    db.flush()
    transaction = db.get(LedgerTransaction, transaction_id)
    assert transaction is not None  # noqa: S101 - just inserted
    return PostResult(transaction, created=True)


def reverse_transaction(
    db: Session,
    *,
    original_id: uuid.UUID,
    reference: str,
    description: str,
    details: dict[str, Any] | None = None,
) -> PostResult:
    """Undo a transaction by posting its mirror image (debits become credits and vice versa).

    The original stays in history untouched. A transaction can be reversed once (UNIQUE
    reverses_transaction_id); a reversal itself can't be reversed. The reversal still has
    to pass the balance check: you can't reverse a salary receipt the user already spent.
    """
    original = db.get(LedgerTransaction, original_id)
    if original is None:
        raise InvalidPosting("unknown transaction")
    if original.kind == TransactionKind.REVERSAL.value:
        raise InvalidPosting("a reversal can't be reversed; post a new transaction instead")

    entries = db.scalars(select(LedgerEntry).where(LedgerEntry.transaction_id == original.id)).all()
    accounts = lock_accounts(db, (entry.account_id for entry in entries))
    flipped = {Side.DEBIT.value: Side.CREDIT, Side.CREDIT.value: Side.DEBIT}
    mirror = [Line(accounts[e.account_id], flipped[e.direction], e.amount_kobo) for e in entries]

    already = db.scalars(
        select(LedgerTransaction).where(LedgerTransaction.reverses_transaction_id == original.id)
    ).one_or_none()
    if already is not None:
        if already.reference == reference:
            return PostResult(already, created=False)
        raise AlreadyReversed(original.id)

    return post_transaction(
        db,
        reference=reference,
        kind=TransactionKind.REVERSAL,
        lines=mirror,
        description=description,
        user_id=original.user_id,
        details={**(details or {}), "reverses_reference": original.reference},
        reverses_transaction_id=original.id,
    )


# ---------------------------------------------------------------------------
# Recipes: the movements PaySplit makes, written once so every stage uses the same lines.
# ---------------------------------------------------------------------------


def record_salary_receipt(
    db: Session,
    *,
    user_id: uuid.UUID,
    amount_kobo: int,
    reference: str,
    fee_kobo: int = 0,
    details: dict[str, Any] | None = None,
) -> PostResult:
    """Confirmed salary pay-in (stage 5).

    The user is owed the FULL amount paid (credit user_salary). PaySplit's cash at the
    provider only grows by what the provider actually settled (amount - fee); the fee is
    PaySplit's expense (debit provider_fees). Debits = credits, so the books still balance.
    """
    if fee_kobo < 0 or fee_kobo >= amount_kobo:
        raise InvalidPosting("the provider fee must be at least 0 and less than the amount")
    salary = get_salary_account(db, user_id)
    lines = [Line(get_system_account(db, AccountType.PROVIDER_CASH), Side.DEBIT, amount_kobo - fee_kobo)]
    if fee_kobo:
        lines.append(Line(get_system_account(db, AccountType.PROVIDER_FEES), Side.DEBIT, fee_kobo))
    lines.append(Line(salary, Side.CREDIT, amount_kobo))
    return post_transaction(
        db,
        reference=reference,
        kind=TransactionKind.SALARY_RECEIPT,
        lines=lines,
        description="Salary received",
        user_id=user_id,
        details=details,
    )


def allocate_to_wallet(
    db: Session, *, wallet: Wallet, amount_kobo: int, reference: str, details: dict[str, Any] | None = None
) -> PostResult:
    """Move unallocated salary into a wallet (split engine, stage 6). Fails with InsufficientFunds if not enough."""
    salary = get_salary_account(db, wallet.user_id, wallet.currency)
    wallet_account = get_wallet_account(db, wallet.id)
    return post_transaction(
        db,
        reference=reference,
        kind=TransactionKind.WALLET_ALLOCATION,
        lines=[Line(salary, Side.DEBIT, amount_kobo), Line(wallet_account, Side.CREDIT, amount_kobo)],
        description=f"Allocated to wallet: {wallet.name}",
        user_id=wallet.user_id,
        details={**(details or {}), "wallet_id": str(wallet.id)},
    )


def reserve_for_payout(
    db: Session,
    *,
    user_id: uuid.UUID,
    amount_kobo: int,
    reference: str,
    description: str,
    details: dict[str, Any] | None = None,
) -> PostResult:
    """Set salary aside for a beneficiary transfer (split engine, stage 6).

    The money leaves the user's salary balance at once (so later rules can't use it again)
    and waits in payouts_in_transit until the provider confirms the transfer (stage 7:
    settle) or it fails (stage 7: reverse back to the salary account).
    """
    salary = get_salary_account(db, user_id)
    transit = get_system_account(db, AccountType.PAYOUTS_IN_TRANSIT)
    return post_transaction(
        db,
        reference=reference,
        kind=TransactionKind.BENEFICIARY_TRANSFER,
        lines=[Line(salary, Side.DEBIT, amount_kobo), Line(transit, Side.CREDIT, amount_kobo)],
        description=description,
        user_id=user_id,
        details=details,
    )


def settle_payout(
    db: Session,
    *,
    user_id: uuid.UUID,
    amount_kobo: int,
    fee_kobo: int,
    reference: str,
    details: dict[str, Any] | None = None,
) -> PostResult:
    """The provider confirmed a beneficiary transfer (stage 7).

    The money set aside in payouts_in_transit has now really left PaySplit's balance at the
    provider: debit payouts_in_transit (PaySplit no longer owes it to anyone), credit provider_cash
    (the asset shrinks). The provider's transfer fee is PaySplit's expense, like the pay-in fee:
    debit provider_fees, credit provider_cash. The user is never charged the fee.
    """
    if fee_kobo < 0:
        raise InvalidPosting("the transfer fee can't be negative")
    transit = get_system_account(db, AccountType.PAYOUTS_IN_TRANSIT)
    cash = get_system_account(db, AccountType.PROVIDER_CASH)
    lines = [Line(transit, Side.DEBIT, amount_kobo), Line(cash, Side.CREDIT, amount_kobo + fee_kobo)]
    if fee_kobo:
        lines.append(Line(get_system_account(db, AccountType.PROVIDER_FEES), Side.DEBIT, fee_kobo))
    return post_transaction(
        db,
        reference=reference,
        kind=TransactionKind.TRANSFER_SETTLEMENT,
        lines=lines,
        description="Beneficiary transfer confirmed by the provider",
        user_id=user_id,
        details=details,
    )


def move_wallet_to_salary(
    db: Session, *, wallet: Wallet, amount_kobo: int, reference: str, details: dict[str, Any] | None = None
) -> PostResult:
    """Wallet back to salary account (FR-11): an internal move, no provider involved."""
    salary = get_salary_account(db, wallet.user_id, wallet.currency)
    wallet_account = get_wallet_account(db, wallet.id)
    return post_transaction(
        db,
        reference=reference,
        kind=TransactionKind.WALLET_TO_SALARY,
        lines=[Line(wallet_account, Side.DEBIT, amount_kobo), Line(salary, Side.CREDIT, amount_kobo)],
        description=f"Moved from wallet to salary account: {wallet.name}",
        user_id=wallet.user_id,
        details={**(details or {}), "wallet_id": str(wallet.id)},
    )


# ---------------------------------------------------------------------------
# Integrity check (admin endpoint now, scheduler reconciliation in stage 8)
# ---------------------------------------------------------------------------


@dataclass
class IntegrityReport:
    transactions_checked: int
    total_debits_kobo: int
    total_credits_kobo: int
    unbalanced_transaction_ids: list[uuid.UUID]
    negative_account_ids: list[uuid.UUID]
    liabilities_kobo: int  # what PaySplit owes users (salary + wallets + payouts in transit)
    provider_cash_kobo: int  # what PaySplit should hold at the provider
    provider_fees_kobo: int = 0  # provider fees PaySplit absorbed on pay-ins

    @property
    def ok(self) -> bool:
        return (
            self.total_debits_kobo == self.total_credits_kobo
            and not self.unbalanced_transaction_ids
            and not self.negative_account_ids
            # Everything owed to users is covered by cash at the provider plus fees PaySplit paid.
            and self.liabilities_kobo == self.provider_cash_kobo + self.provider_fees_kobo
        )


def check_integrity(db: Session) -> IntegrityReport:
    """Re-checks the whole ledger from scratch. The database already enforces most of this;
    this proves it, and would catch a problem introduced outside the app (e.g. manual SQL)."""
    signed = case((LedgerEntry.direction == Side.DEBIT.value, LedgerEntry.amount_kobo), else_=-LedgerEntry.amount_kobo)
    unbalanced = db.scalars(
        select(LedgerEntry.transaction_id)
        .group_by(LedgerEntry.transaction_id, LedgerEntry.currency)
        .having(func.sum(signed) != 0)
        .limit(50)
    ).all()
    debit_total, credit_total = db.execute(
        select(
            func.coalesce(func.sum(case((LedgerEntry.direction == "debit", LedgerEntry.amount_kobo), else_=0)), 0),
            func.coalesce(func.sum(case((LedgerEntry.direction == "credit", LedgerEntry.amount_kobo), else_=0)), 0),
        )
    ).one()
    transactions_checked = db.scalar(select(func.count()).select_from(LedgerTransaction)) or 0

    per_account = db.execute(
        select(LedgerAccount.id, LedgerAccount.type, LedgerAccount.allow_negative, func.sum(_signed_amount()))
        .join(LedgerEntry, LedgerEntry.account_id == LedgerAccount.id)
        .group_by(LedgerAccount.id)
    ).all()
    negative = [account_id for account_id, _, allow_negative, total in per_account if not allow_negative and total < 0]

    def total_of(*kinds: AccountType) -> int:
        wanted = {k.value for k in kinds}
        return sum(int(total) for _, kind, _, total in per_account if kind in wanted)

    provider_cash = total_of(AccountType.PROVIDER_CASH)
    provider_fees = total_of(AccountType.PROVIDER_FEES)
    liabilities = total_of(AccountType.USER_SALARY, AccountType.USER_WALLET, AccountType.PAYOUTS_IN_TRANSIT)

    return IntegrityReport(
        transactions_checked=int(transactions_checked),
        total_debits_kobo=int(debit_total),
        total_credits_kobo=int(credit_total),
        unbalanced_transaction_ids=list(dict.fromkeys(unbalanced)),
        negative_account_ids=negative,
        liabilities_kobo=liabilities,
        provider_cash_kobo=provider_cash,
        provider_fees_kobo=provider_fees,
    )
