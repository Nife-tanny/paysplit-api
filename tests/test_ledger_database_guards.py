"""The database itself protects the ledger, even from code that skips the ledger service.

These tests write raw SQL on purpose, as a buggy or malicious piece of code
might. PostgreSQL must refuse each attempt.
"""

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from app.models import AccountType
from app.services import ledger
from tests.helpers import new_user


@pytest.fixture
def posted(db: Session) -> dict[str, uuid.UUID]:
    """One real salary receipt, plus the ids the raw-SQL tests need."""
    user = new_user(db)
    result = ledger.record_salary_receipt(db, user_id=user.id, amount_kobo=10_000, reference="salary:pay_1")
    db.commit()
    return {
        "user": user.id,
        "transaction": result.transaction.id,
        "cash": ledger.get_system_account(db, AccountType.PROVIDER_CASH).id,
        "salary": ledger.get_salary_account(db, user.id).id,
    }


def insert_header(db: Session, reference: str) -> uuid.UUID:
    txn_id = uuid.uuid4()
    db.execute(
        text(
            "INSERT INTO ledger_transactions (id, reference, kind, description, details, created_at) "
            "VALUES (:id, :ref, 'salary_receipt', 'raw', '{}', now())"
        ),
        {"id": txn_id, "ref": reference},
    )
    return txn_id


def insert_entry(db: Session, txn_id: uuid.UUID, account_id: uuid.UUID, direction: str, amount: int, currency="NGN"):  # noqa: ANN001, ANN201
    db.execute(
        text(
            "INSERT INTO ledger_entries (id, transaction_id, account_id, currency, direction, amount_kobo, created_at) "
            "VALUES (:id, :txn, :acc, :cur, :dir, :amt, now())"
        ),
        {"id": uuid.uuid4(), "txn": txn_id, "acc": account_id, "cur": currency, "dir": direction, "amt": amount},
    )


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE ledger_entries SET amount_kobo = 1",
        "DELETE FROM ledger_entries",
        "UPDATE ledger_transactions SET description = 'edited'",
        "DELETE FROM ledger_transactions",
    ],
)
def test_ledger_history_cannot_be_edited_or_deleted(db: Session, posted: dict, statement: str) -> None:
    with pytest.raises(DBAPIError, match="append-only"):
        db.execute(text(statement))
    db.rollback()


def test_unbalanced_transaction_is_rejected_at_commit(db: Session, posted: dict) -> None:
    txn = insert_header(db, "raw:unbalanced")
    insert_entry(db, txn, posted["cash"], "debit", 1_000)
    insert_entry(db, txn, posted["salary"], "credit", 999)
    with pytest.raises(IntegrityError, match="not balanced"):
        db.commit()
    db.rollback()


def test_transaction_without_entries_is_rejected_at_commit(db: Session, posted: dict) -> None:
    insert_header(db, "raw:empty")
    with pytest.raises(IntegrityError, match="at least two entries"):
        db.commit()
    db.rollback()


def test_single_entry_transaction_is_rejected_at_commit(db: Session, posted: dict) -> None:
    txn = insert_header(db, "raw:single")
    insert_entry(db, txn, posted["salary"], "credit", 1_000)
    with pytest.raises(IntegrityError, match="at least two entries"):
        db.commit()
    db.rollback()


@pytest.mark.parametrize("amount", [0, -1_000])
def test_zero_or_negative_amounts_are_rejected(db: Session, posted: dict, amount: int) -> None:
    txn = insert_header(db, "raw:amount")
    with pytest.raises(IntegrityError, match="amount_positive"):
        insert_entry(db, txn, posted["cash"], "debit", amount)
    db.rollback()


def test_entry_currency_must_match_account_currency(db: Session, posted: dict) -> None:
    txn = insert_header(db, "raw:currency")
    with pytest.raises(IntegrityError, match="fk_ledger_entries_account_currency"):
        insert_entry(db, txn, posted["cash"], "debit", 1_000, currency="USD")
    db.rollback()


def test_duplicate_reference_is_rejected(db: Session, posted: dict) -> None:
    with pytest.raises(IntegrityError, match="uq_ledger_transactions_reference"):
        insert_header(db, "salary:pay_1")
    db.rollback()


def test_a_balanced_raw_transaction_is_accepted(db: Session, posted: dict) -> None:
    """Control test: the guards above fail for the right reason, not because raw inserts never work."""
    txn = insert_header(db, "raw:ok")
    insert_entry(db, txn, posted["cash"], "debit", 1_000)
    insert_entry(db, txn, posted["salary"], "credit", 1_000)
    db.commit()
    assert ledger.balance(db, posted["salary"]) == 11_000


@pytest.mark.parametrize(
    ("category", "target", "constraint"),
    [("rent", -1, "target_positive"), ("rent", 0, "target_positive"), ("yacht", None, "category_valid")],
)
def test_wallet_target_and_category_are_checked_by_the_database(
    db: Session, posted: dict, category: str, target: int | None, constraint: str
) -> None:
    with pytest.raises(IntegrityError, match=constraint):
        db.execute(
            text(
                "INSERT INTO wallets (id, user_id, name, category, target_amount_kobo, currency, created_at, "
                "updated_at) "
                "VALUES (gen_random_uuid(), :user_id, 'W', :category, :target, 'NGN', now(), now())"
            ),
            {"user_id": posted["user"], "category": category, "target": target},
        )
    db.rollback()
