"""Money stays correct when many requests hit the same accounts at the same moment.

Each test starts several threads, each with its OWN database session (like
separate API requests or worker processes), and releases them together with a
barrier. The row locks and unique constraints must make the outcome exactly
what a one-at-a-time run would give.
"""

import threading
from collections.abc import Callable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.db.session import get_sessionmaker
from app.models import LedgerAccount, LedgerTransaction, Wallet
from app.models.wallet import WalletCategory
from app.services import ledger, wallets
from app.services.audit import RequestContext
from app.services.ledger import AccountClosed, AlreadyReversed, InsufficientFunds
from tests.helpers import new_user
from tests.test_ledger import assert_books_balance, make_wallet

THREADS = 5


def run_together(work: Callable[[Session, int], object], threads: int = THREADS) -> tuple[list, list[Exception]]:
    """Run work(session, index) in parallel threads; return (results, errors)."""
    barrier = threading.Barrier(threads)
    results: list = []
    errors: list[Exception] = []
    lock = threading.Lock()

    def target(index: int) -> None:
        with get_sessionmaker()() as session:
            barrier.wait()
            try:
                outcome = work(session, index)
                session.commit()
                with lock:
                    results.append(outcome)
            except Exception as exc:  # noqa: BLE001 - collected and asserted on below
                session.rollback()
                with lock:
                    errors.append(exc)

    pool = [threading.Thread(target=target, args=(i,)) for i in range(threads)]
    for thread in pool:
        thread.start()
    for thread in pool:
        thread.join()
    return results, errors


def test_concurrent_allocations_never_overspend(db: Session) -> None:
    """₦10 in the salary account, five simultaneous ₦3 allocations: exactly three fit."""
    user = new_user(db)
    wallet = make_wallet(db, user.id)
    ledger.record_salary_receipt(db, user_id=user.id, amount_kobo=1_000, reference="salary:pay_1")
    db.commit()

    def allocate(session: Session, index: int) -> object:
        own_wallet = session.get(Wallet, wallet.id)
        return ledger.allocate_to_wallet(session, wallet=own_wallet, amount_kobo=300, reference=f"split:{index}")

    results, errors = run_together(allocate)

    assert len(results) == 3
    assert len(errors) == 2 and all(isinstance(e, InsufficientFunds) for e in errors)
    db.expire_all()
    assert ledger.balance(db, ledger.get_salary_account(db, user.id).id) == 100
    assert ledger.balance(db, ledger.get_wallet_account(db, wallet.id).id) == 900
    assert_books_balance(db)


def test_concurrent_duplicate_salary_notifications_record_one_receipt(db: Session) -> None:
    """The same pay-in reported five times at once (e.g. webhook retries) is counted once."""
    user = new_user(db)
    ledger.get_salary_account(db, user.id)
    db.commit()

    def receive(session: Session, index: int) -> bool:
        return ledger.record_salary_receipt(
            session, user_id=user.id, amount_kobo=50_000, reference="salary:pay_same"
        ).created

    results, errors = run_together(receive)

    assert errors == []
    assert sorted(results) == [False, False, False, False, True]
    assert db.scalar(select(func.count()).select_from(LedgerTransaction)) == 1
    assert ledger.balance(db, ledger.get_salary_account(db, user.id).id) == 50_000
    assert_books_balance(db)


def test_concurrent_reversals_reverse_once(db: Session) -> None:
    user = new_user(db)
    receipt = ledger.record_salary_receipt(db, user_id=user.id, amount_kobo=50_000, reference="salary:pay_1")
    db.commit()

    def reverse(session: Session, index: int) -> object:
        return ledger.reverse_transaction(
            session, original_id=receipt.transaction.id, reference=f"rev:{index}", description="r"
        )

    results, errors = run_together(reverse)

    assert len(results) == 1
    assert len(errors) == THREADS - 1 and all(isinstance(e, AlreadyReversed) for e in errors)
    assert ledger.balance(db, ledger.get_salary_account(db, user.id).id) == 0
    assert_books_balance(db)


def test_first_salary_account_is_created_once_under_concurrency(db: Session) -> None:
    user = new_user(db)

    def open_account(session: Session, index: int) -> object:
        return ledger.get_salary_account(session, user.id).id

    results, errors = run_together(open_account)

    assert errors == []
    assert len(set(results)) == 1
    assert db.scalar(select(func.count()).select_from(LedgerAccount)) == 1


def test_wallet_delete_racing_an_allocation_never_loses_money(db: Session) -> None:
    """Delete and allocate at the same instant, 10 rounds. Either the delete wins (and the
    allocation is refused because the account is closed) or the allocation wins (and the
    delete is refused because the wallet holds money). Never a deleted wallet with money in it."""
    user = new_user(db)
    ledger.record_salary_receipt(db, user_id=user.id, amount_kobo=1_000_000, reference="salary:pay_1")
    db.commit()

    for round_number in range(10):
        wallet = make_wallet(db, user.id, name=f"Race {round_number}")

        def work(session: Session, index: int, wallet_id=wallet.id, n=round_number) -> str:  # noqa: ANN001
            if index == 0:
                wallets.delete_wallet(session, RequestContext(), user.id, wallet_id)
                return "deleted"
            own_wallet = session.get(Wallet, wallet_id)
            ledger.allocate_to_wallet(session, wallet=own_wallet, amount_kobo=100, reference=f"split:race:{n}")
            return "allocated"

        results, errors = run_together(work, threads=2)

        assert len(results) == 1 and len(errors) == 1
        db.expire_all()
        deleted = db.get(Wallet, wallet.id).deleted_at is not None
        balance = ledger.balance(db, ledger.get_wallet_account(db, wallet.id).id)
        if results == ["deleted"]:
            assert isinstance(errors[0], AccountClosed)
            assert deleted and balance == 0
        else:
            assert isinstance(errors[0], AppError) and errors[0].code == "wallet_not_empty"
            assert not deleted and balance == 100
    assert_books_balance(db)


def test_concurrent_wallet_creation_with_the_same_name_creates_one(db: Session) -> None:
    user = new_user(db)

    def create(session: Session, index: int) -> object:
        return wallets.create_wallet(
            session,
            RequestContext(),
            user.id,
            name="Rent" if index % 2 else "rent",
            category=WalletCategory.RENT,
            target_amount_kobo=None,
            description=None,
        )

    results, errors = run_together(create)

    assert len(results) == 1
    assert len(errors) == THREADS - 1 and all(getattr(e, "code", None) == "wallet_name_taken" for e in errors)
    assert db.scalar(select(func.count()).select_from(Wallet)) == 1
    assert db.scalar(select(func.count()).select_from(LedgerAccount)) == 1
