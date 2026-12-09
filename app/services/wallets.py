"""Wallet business rules (FR-09, FR-10).

- Wallets are allowed before KYC approval (FR-06 lists "create or edit Wallet
  configurations" as allowed): they are configuration, not money movement.
- Every wallet gets its own ledger account, created in the same database
  transaction, so a wallet can never exist without one.
- A wallet belongs to one user. Every lookup filters by the caller's user id,
  so asking for someone else's wallet gives 404 (we don't even confirm it exists).
- "Deleting" archives the wallet (sets deleted_at) and closes its ledger account.
  It is refused while the wallet holds money or a split rule still points at it,
  and history is never removed.
"""

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.db.base import utcnow
from app.models.ledger import LedgerAccount, LedgerEntry, LedgerTransaction, Side, TransactionKind
from app.models.split_rule import SplitRule
from app.models.user import User
from app.models.wallet import Wallet, WalletCategory
from app.services import audit, ledger
from app.services.audit import RequestContext

# Abuse guard: plenty for real use (FR-09 lists 8 categories), stops scripted spam.
MAX_ACTIVE_WALLETS = 20

NAME_INDEX = "uq_wallets_user_active_name"


def _not_found() -> AppError:
    return AppError("not_found", "Wallet not found.", status_code=404)


def _name_taken() -> AppError:
    return AppError("wallet_name_taken", "You already have a wallet with this name.", status_code=409)


@dataclass
class WalletView:
    """A wallet plus the numbers calculated from the ledger."""

    wallet: Wallet
    balance_kobo: int
    total_allocated_kobo: int = 0
    total_moved_to_salary_kobo: int = 0
    split_rule_id: uuid.UUID | None = None


def rule_id_for(db: Session, wallet_id: uuid.UUID) -> uuid.UUID | None:
    """The wallet's split rule (at most one, FR-09), ignoring deleted rules."""
    return db.scalar(select(SplitRule.id).where(SplitRule.wallet_id == wallet_id, SplitRule.deleted_at.is_(None)))


def _audit(db: Session, ctx: RequestContext, action: str, user_id: uuid.UUID, wallet_id: uuid.UUID, **details: Any):
    audit.record(
        db, ctx, action, actor_type="user", actor_id=user_id, target_type="wallet", target_id=wallet_id, details=details
    )


def _name_in_use(db: Session, user_id: uuid.UUID, name: str, exclude: uuid.UUID | None = None) -> bool:
    query = select(Wallet.id).where(
        Wallet.user_id == user_id, Wallet.deleted_at.is_(None), func.lower(Wallet.name) == name.lower()
    )
    if exclude is not None:
        query = query.where(Wallet.id != exclude)
    return db.scalar(query) is not None


def _commit_or_name_taken(db: Session) -> None:
    """The unique index is the final word on names (it also covers races the checks above can't see)."""
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if NAME_INDEX in str(exc.orig):
            raise _name_taken() from exc
        raise


def create_wallet(
    db: Session,
    ctx: RequestContext,
    user_id: uuid.UUID,
    *,
    name: str,
    category: WalletCategory,
    target_amount_kobo: int | None,
    description: str | None,
) -> WalletView:
    # Lock the user's row so two simultaneous "create wallet" calls from the same user run
    # one after the other: the wallet-count limit and the name check stay exact.
    db.execute(select(User.id).where(User.id == user_id).with_for_update())

    active = db.scalar(select(func.count()).where(Wallet.user_id == user_id, Wallet.deleted_at.is_(None))) or 0
    if active >= MAX_ACTIVE_WALLETS:
        raise AppError(
            "wallet_limit_reached", f"You can have at most {MAX_ACTIVE_WALLETS} active wallets.", status_code=409
        )
    if _name_in_use(db, user_id, name):
        raise _name_taken()

    wallet = Wallet(
        user_id=user_id,
        name=name,
        category=category.value,
        target_amount_kobo=target_amount_kobo,
        description=description,
    )
    db.add(wallet)
    db.flush()  # gives the wallet its id
    ledger.open_wallet_account(db, wallet)
    _audit(db, ctx, "wallet.created", user_id, wallet.id, category=wallet.category, has_target=bool(target_amount_kobo))
    _commit_or_name_taken(db)
    return WalletView(wallet, balance_kobo=0)


def _get_owned(db: Session, user_id: uuid.UUID, wallet_id: uuid.UUID) -> Wallet:
    wallet = db.scalars(select(Wallet).where(Wallet.id == wallet_id, Wallet.user_id == user_id)).one_or_none()
    if wallet is None:
        raise _not_found()
    return wallet


def get_wallet(db: Session, user_id: uuid.UUID, wallet_id: uuid.UUID) -> WalletView:
    wallet = _get_owned(db, user_id, wallet_id)
    account = ledger.get_wallet_account(db, wallet.id)
    totals = ledger.totals_by_kind(db, account.id)
    allocation, to_salary = TransactionKind.WALLET_ALLOCATION.value, TransactionKind.WALLET_TO_SALARY.value
    return WalletView(
        wallet,
        balance_kobo=ledger.balance(db, account.id),
        # Allocations credit the wallet; their reversals (counted under the same kind) debit it.
        total_allocated_kobo=totals.get((allocation, Side.CREDIT.value), 0)
        - totals.get((allocation, Side.DEBIT.value), 0),
        total_moved_to_salary_kobo=totals.get((to_salary, Side.DEBIT.value), 0)
        - totals.get((to_salary, Side.CREDIT.value), 0),
        split_rule_id=rule_id_for(db, wallet.id),
    )


def list_wallets(
    db: Session,
    user_id: uuid.UUID,
    *,
    category: WalletCategory | None,
    include_deleted: bool,
    limit: int,
    offset: int,
) -> tuple[list[WalletView], int]:
    filters = [Wallet.user_id == user_id]
    if category is not None:
        filters.append(Wallet.category == category.value)
    if not include_deleted:
        filters.append(Wallet.deleted_at.is_(None))

    total = db.scalar(select(func.count()).select_from(Wallet).where(*filters)) or 0
    rows = db.execute(
        select(Wallet, LedgerAccount.id)
        .join(LedgerAccount, LedgerAccount.wallet_id == Wallet.id)
        .where(*filters)
        .order_by(Wallet.created_at, Wallet.id)  # stable order so pages don't overlap
        .limit(limit)
        .offset(offset)
    ).all()
    # One balance query for the whole page instead of one per wallet.
    amounts = ledger.balances(db, [account_id for _, account_id in rows])
    return [WalletView(wallet, amounts[account_id]) for wallet, account_id in rows], int(total)


def update_wallet(
    db: Session, ctx: RequestContext, user_id: uuid.UUID, wallet_id: uuid.UUID, changes: dict[str, Any]
) -> WalletView:
    """`changes` holds only the fields the client sent, so a null target means "remove it"."""
    wallet = _get_owned(db, user_id, wallet_id)
    if wallet.is_deleted:
        raise AppError("wallet_deleted", "A deleted wallet can't be edited.", status_code=409)
    if changes.get("name") is None:
        changes.pop("name", None)  # name and category are required; null means "leave as is"
    if changes.get("category") is None:
        changes.pop("category", None)
    if "name" in changes and _name_in_use(db, user_id, changes["name"], exclude=wallet.id):
        raise _name_taken()

    changed_fields = []
    for field, value in changes.items():
        value = value.value if isinstance(value, WalletCategory) else value
        if getattr(wallet, field) != value:
            setattr(wallet, field, value)
            changed_fields.append(field)
    if changed_fields:
        _audit(db, ctx, "wallet.updated", user_id, wallet.id, fields=sorted(changed_fields))
        _commit_or_name_taken(db)
    return get_wallet(db, user_id, wallet_id)


def delete_wallet(db: Session, ctx: RequestContext, user_id: uuid.UUID, wallet_id: uuid.UUID) -> None:
    """Archive a wallet. Refused while it holds money (FR-09: never silently deleted).

    The wallet's ledger account is locked first. Every posting locks the same row, so a
    split allocation can't slip money into the wallet between our balance check and the
    close: one waits for the other. Closed accounts refuse new entries.
    """
    wallet = _get_owned(db, user_id, wallet_id)
    if wallet.is_deleted:
        return  # deleting twice has the same result as deleting once
    account = ledger.get_wallet_account(db, wallet.id)
    ledger.lock_accounts(db, [account.id])
    db.refresh(wallet)
    if wallet.is_deleted:  # another request deleted it while we waited for the lock
        db.rollback()
        return

    # A split rule still sending money here must be deleted first (stage 4), so a rule
    # can never point at an archived wallet.
    rule_id = rule_id_for(db, wallet.id)
    if rule_id is not None:
        db.rollback()
        raise AppError(
            "destination_has_rule",
            "A split rule still sends money to this wallet. Delete the rule first.",
            status_code=409,
            details={"split_rule_id": str(rule_id)},
        )

    balance_kobo = ledger.balance(db, account.id)
    if balance_kobo != 0:
        _audit(db, ctx, "wallet.delete_refused", user_id, wallet.id, reason="non_zero_balance")
        db.commit()  # keep the audit entry (and release the lock)
        raise AppError(
            "wallet_not_empty",
            "This wallet still holds money. Move the balance out before deleting it.",
            status_code=409,
            details={"balance_kobo": balance_kobo, "currency": wallet.currency},
        )

    now = utcnow()
    wallet.deleted_at = now
    db.get(LedgerAccount, account.id).closed_at = now  # type: ignore[union-attr]
    _audit(db, ctx, "wallet.deleted", user_id, wallet.id)
    db.commit()


def wallet_activity(
    db: Session, user_id: uuid.UUID, wallet_id: uuid.UUID, *, limit: int, offset: int
) -> tuple[list[tuple[LedgerEntry, LedgerTransaction]], int]:
    """The wallet's ledger lines, newest first."""
    wallet = _get_owned(db, user_id, wallet_id)
    account = ledger.get_wallet_account(db, wallet.id)
    total = db.scalar(select(func.count()).select_from(LedgerEntry).where(LedgerEntry.account_id == account.id)) or 0
    rows = db.execute(
        select(LedgerEntry, LedgerTransaction)
        .join(LedgerTransaction, LedgerTransaction.id == LedgerEntry.transaction_id)
        .where(LedgerEntry.account_id == account.id)
        .order_by(LedgerEntry.created_at.desc(), LedgerEntry.id.desc())
        .limit(limit)
        .offset(offset)
    ).all()
    return [(entry, txn) for entry, txn in rows], int(total)
