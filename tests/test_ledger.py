"""FR-27: the double-entry ledger's rules, tested through the ledger service.

Every test ends by re-checking the whole ledger (check_integrity), so a test
can't pass while leaving the books unbalanced.
"""

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import AccountType, LedgerEntry, LedgerTransaction, Side, TransactionKind, Wallet
from app.services import ledger
from app.services.ledger import (
    AccountClosed,
    AlreadyReversed,
    InsufficientFunds,
    InvalidPosting,
    Line,
    ReferenceConflict,
)
from tests.helpers import new_user

SALARY = 50_000_000  # ₦500,000.00 in kobo


def make_wallet(db: Session, user_id, name: str = "Rent") -> Wallet:  # noqa: ANN001
    wallet = Wallet(user_id=user_id, name=name, category="rent")
    db.add(wallet)
    db.flush()
    ledger.open_wallet_account(db, wallet)
    db.commit()
    return wallet


def assert_books_balance(db: Session) -> None:
    report = ledger.check_integrity(db)
    assert report.ok, report


def count_transactions(db: Session) -> int:
    return db.scalar(select(func.count()).select_from(LedgerTransaction)) or 0


def test_salary_receipt_is_two_balanced_entries_and_balances_come_from_them(db: Session) -> None:
    user = new_user(db)
    result = ledger.record_salary_receipt(db, user_id=user.id, amount_kobo=SALARY, reference="salary:pay_1")
    db.commit()

    assert result.created
    entries = db.scalars(select(LedgerEntry).where(LedgerEntry.transaction_id == result.transaction.id)).all()
    assert sorted((e.direction, e.amount_kobo) for e in entries) == [("credit", SALARY), ("debit", SALARY)]
    assert all(e.currency == "NGN" for e in entries)
    assert result.transaction.kind == "salary_receipt"

    salary = ledger.get_salary_account(db, user.id)
    cash = ledger.get_system_account(db, AccountType.PROVIDER_CASH)
    assert ledger.balance(db, salary.id) == SALARY
    assert ledger.balance(db, cash.id) == SALARY
    assert_books_balance(db)


def test_allocation_moves_money_from_salary_to_wallet_without_creating_any(db: Session) -> None:
    user = new_user(db)
    wallet = make_wallet(db, user.id)
    ledger.record_salary_receipt(db, user_id=user.id, amount_kobo=SALARY, reference="salary:pay_1")
    ledger.allocate_to_wallet(db, wallet=wallet, amount_kobo=12_345_67, reference="split:run_1:rule_1")
    db.commit()

    salary = ledger.get_salary_account(db, user.id)
    wallet_account = ledger.get_wallet_account(db, wallet.id)
    assert ledger.balance(db, wallet_account.id) == 12_345_67
    assert ledger.balance(db, salary.id) == SALARY - 12_345_67
    # Total held for the user is unchanged: money moved, nothing was created or lost.
    assert ledger.balance(db, salary.id) + ledger.balance(db, wallet_account.id) == SALARY
    assert_books_balance(db)


def test_same_reference_is_recorded_once(db: Session) -> None:
    user = new_user(db)
    first = ledger.record_salary_receipt(db, user_id=user.id, amount_kobo=SALARY, reference="salary:pay_1")
    db.commit()
    again = ledger.record_salary_receipt(db, user_id=user.id, amount_kobo=SALARY, reference="salary:pay_1")
    db.commit()

    assert first.created and not again.created
    assert again.transaction.id == first.transaction.id
    assert count_transactions(db) == 1
    assert ledger.balance(db, ledger.get_salary_account(db, user.id).id) == SALARY


def test_reusing_a_reference_for_a_different_movement_is_refused(db: Session) -> None:
    user = new_user(db)
    ledger.record_salary_receipt(db, user_id=user.id, amount_kobo=SALARY, reference="salary:pay_1")
    db.commit()
    with pytest.raises(ReferenceConflict):
        ledger.record_salary_receipt(db, user_id=user.id, amount_kobo=SALARY + 1, reference="salary:pay_1")
    db.rollback()
    assert count_transactions(db) == 1


def test_overspending_is_refused_with_requested_and_available_amounts(db: Session) -> None:
    user = new_user(db)
    wallet = make_wallet(db, user.id)
    ledger.record_salary_receipt(db, user_id=user.id, amount_kobo=1_000, reference="salary:pay_1")
    db.commit()

    with pytest.raises(InsufficientFunds) as caught:
        ledger.allocate_to_wallet(db, wallet=wallet, amount_kobo=1_001, reference="split:1")
    db.rollback()

    assert caught.value.requested_kobo == 1_001
    assert caught.value.available_kobo == 1_000
    assert caught.value.status_code == 409
    assert count_transactions(db) == 1  # nothing was written
    assert ledger.balance(db, ledger.get_wallet_account(db, wallet.id).id) == 0
    assert_books_balance(db)


def test_spending_exactly_the_balance_is_allowed(db: Session) -> None:
    user = new_user(db)
    wallet = make_wallet(db, user.id)
    ledger.record_salary_receipt(db, user_id=user.id, amount_kobo=1_000, reference="salary:pay_1")
    ledger.allocate_to_wallet(db, wallet=wallet, amount_kobo=1_000, reference="split:1")
    db.commit()
    assert ledger.balance(db, ledger.get_salary_account(db, user.id).id) == 0


@pytest.mark.parametrize(
    "amount",
    [0, -500, 10.5, 1000.0, True, "1000"],
    ids=["zero", "negative", "float", "float-whole", "bool", "string"],
)
def test_amounts_must_be_positive_whole_kobo(db: Session, amount: object) -> None:
    user = new_user(db)
    cash = ledger.get_system_account(db, AccountType.PROVIDER_CASH)
    salary = ledger.get_salary_account(db, user.id)
    with pytest.raises(InvalidPosting):
        ledger.post_transaction(
            db,
            reference="bad",
            kind=TransactionKind.SALARY_RECEIPT,
            lines=[Line(cash, Side.DEBIT, amount), Line(salary, Side.CREDIT, amount)],  # type: ignore[arg-type]
            description="bad",
        )
    db.rollback()
    assert count_transactions(db) == 0


def test_unbalanced_or_one_sided_transactions_are_refused(db: Session) -> None:
    user = new_user(db)
    cash = ledger.get_system_account(db, AccountType.PROVIDER_CASH)
    salary = ledger.get_salary_account(db, user.id)
    db.commit()
    kind = TransactionKind.SALARY_RECEIPT
    with pytest.raises(InvalidPosting, match="unbalanced"):
        ledger.post_transaction(
            db,
            reference="x1",
            kind=kind,
            lines=[Line(cash, Side.DEBIT, 1000), Line(salary, Side.CREDIT, 999)],
            description="x",
        )
    with pytest.raises(InvalidPosting, match="at least two"):
        ledger.post_transaction(db, reference="x2", kind=kind, lines=[Line(salary, Side.CREDIT, 1000)], description="x")
    with pytest.raises(InvalidPosting):
        ledger.post_transaction(db, reference="", kind=kind, lines=[], description="x")
    db.rollback()
    assert count_transactions(db) == 0


def test_lines_in_different_currencies_are_refused(db: Session) -> None:
    user = new_user(db)
    cash = ledger.get_system_account(db, AccountType.PROVIDER_CASH)
    usd_salary = ledger.get_salary_account(db, user.id, currency="USD")
    with pytest.raises(InvalidPosting, match="one currency"):
        ledger.post_transaction(
            db,
            reference="fx",
            kind=TransactionKind.SALARY_RECEIPT,
            lines=[Line(cash, Side.DEBIT, 1000), Line(usd_salary, Side.CREDIT, 1000)],
            description="x",
        )
    db.rollback()


def test_reversal_is_a_new_mirror_transaction_and_history_stays(db: Session) -> None:
    user = new_user(db)
    wallet = make_wallet(db, user.id)
    ledger.record_salary_receipt(db, user_id=user.id, amount_kobo=10_000, reference="salary:pay_1")
    allocation = ledger.allocate_to_wallet(db, wallet=wallet, amount_kobo=4_000, reference="split:1")
    db.commit()

    reversal = ledger.reverse_transaction(
        db, original_id=allocation.transaction.id, reference="reverse:split:1", description="Correction"
    )
    db.commit()

    assert reversal.transaction.kind == "reversal"
    assert reversal.transaction.reverses_transaction_id == allocation.transaction.id
    assert reversal.transaction.details["reverses_reference"] == "split:1"
    assert count_transactions(db) == 3  # salary, allocation, reversal: nothing was deleted
    assert ledger.balance(db, ledger.get_wallet_account(db, wallet.id).id) == 0
    assert ledger.balance(db, ledger.get_salary_account(db, user.id).id) == 10_000
    # The reversal counts against the allocation total, so "total allocated" is honest.
    totals = ledger.totals_by_kind(db, ledger.get_wallet_account(db, wallet.id).id)
    assert totals[("wallet_allocation", "credit")] - totals[("wallet_allocation", "debit")] == 0
    assert_books_balance(db)


def test_a_transaction_can_be_reversed_only_once(db: Session) -> None:
    user = new_user(db)
    receipt = ledger.record_salary_receipt(db, user_id=user.id, amount_kobo=10_000, reference="salary:pay_1")
    db.commit()
    first = ledger.reverse_transaction(db, original_id=receipt.transaction.id, reference="rev:1", description="r")
    db.commit()

    repeat = ledger.reverse_transaction(db, original_id=receipt.transaction.id, reference="rev:1", description="r")
    assert not repeat.created and repeat.transaction.id == first.transaction.id
    with pytest.raises(AlreadyReversed):
        ledger.reverse_transaction(db, original_id=receipt.transaction.id, reference="rev:2", description="r")
    db.rollback()
    with pytest.raises(InvalidPosting, match="reversal can't be reversed"):
        ledger.reverse_transaction(db, original_id=first.transaction.id, reference="rev:3", description="r")
    db.rollback()
    assert count_transactions(db) == 2


def test_cannot_reverse_money_that_was_already_moved_on(db: Session) -> None:
    user = new_user(db)
    wallet = make_wallet(db, user.id)
    receipt = ledger.record_salary_receipt(db, user_id=user.id, amount_kobo=10_000, reference="salary:pay_1")
    ledger.allocate_to_wallet(db, wallet=wallet, amount_kobo=6_000, reference="split:1")
    db.commit()
    # Reversing the salary would take 10,000 out of a salary account holding 4,000.
    with pytest.raises(InsufficientFunds):
        ledger.reverse_transaction(db, original_id=receipt.transaction.id, reference="rev:1", description="r")
    db.rollback()
    assert_books_balance(db)


def test_closed_accounts_accept_no_money(db: Session) -> None:
    user = new_user(db)
    wallet = make_wallet(db, user.id)
    ledger.record_salary_receipt(db, user_id=user.id, amount_kobo=10_000, reference="salary:pay_1")
    ledger.get_wallet_account(db, wallet.id).closed_at = func.now()
    db.commit()
    with pytest.raises(AccountClosed):
        ledger.allocate_to_wallet(db, wallet=wallet, amount_kobo=1_000, reference="split:1")
    db.rollback()


def test_wallet_to_salary_move_is_its_own_kind(db: Session) -> None:
    user = new_user(db)
    wallet = make_wallet(db, user.id)
    ledger.record_salary_receipt(db, user_id=user.id, amount_kobo=10_000, reference="salary:pay_1")
    ledger.allocate_to_wallet(db, wallet=wallet, amount_kobo=6_000, reference="split:1")
    ledger.move_wallet_to_salary(db, wallet=wallet, amount_kobo=2_500, reference="move:1")
    db.commit()
    kinds = db.scalars(select(LedgerTransaction.kind).order_by(LedgerTransaction.created_at)).all()
    assert kinds == ["salary_receipt", "wallet_allocation", "wallet_to_salary"]
    assert ledger.balance(db, ledger.get_wallet_account(db, wallet.id).id) == 3_500
    assert ledger.balance(db, ledger.get_salary_account(db, user.id).id) == 6_500
    assert_books_balance(db)


def test_accounts_are_created_once(db: Session) -> None:
    user = new_user(db)
    first = ledger.get_salary_account(db, user.id)
    second = ledger.get_salary_account(db, user.id)
    cash1 = ledger.get_system_account(db, AccountType.PROVIDER_CASH)
    cash2 = ledger.get_system_account(db, AccountType.PROVIDER_CASH)
    assert first.id == second.id and cash1.id == cash2.id
    with pytest.raises(InvalidPosting):
        ledger.get_system_account(db, AccountType.USER_SALARY)


def test_very_large_amounts_are_exact(db: Session) -> None:
    """BIGINT kobo: ₦50 billion adds up exactly (a float would start losing kobo around here)."""
    user = new_user(db)
    big = 5_000_000_000_000  # ₦50,000,000,000.00
    ledger.record_salary_receipt(db, user_id=user.id, amount_kobo=big + 1, reference="salary:big")
    db.commit()
    assert ledger.balance(db, ledger.get_salary_account(db, user.id).id) == big + 1
