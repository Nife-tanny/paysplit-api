"""Admin ledger integrity check: the books reconcile, and a broken ledger is detected."""

import uuid

from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.models import AuditLog, Wallet
from app.providers.email import InMemoryEmailSender
from app.services import auth, ledger
from tests.helpers import PASSWORD, bearer, new_user, signed_in_user


def admin_headers(api: TestClient, db: Session) -> dict[str, str]:
    auth.create_admin(db, email="ops@example.com", password=PASSWORD, first_name="O", last_name="A")
    tokens = api.post("/v1/admin/auth/login", json={"email": "ops@example.com", "password": PASSWORD}).json()
    return bearer(tokens)


def test_integrity_report_on_a_healthy_ledger(api: TestClient, db: Session) -> None:
    user = new_user(db)
    wallet = Wallet(user_id=user.id, name="Rent", category="rent")
    db.add(wallet)
    db.flush()
    ledger.open_wallet_account(db, wallet)
    ledger.record_salary_receipt(db, user_id=user.id, amount_kobo=50_000, reference="salary:1")
    ledger.allocate_to_wallet(db, wallet=wallet, amount_kobo=20_000, reference="split:1")
    db.commit()

    body = api.get("/v1/admin/ledger/integrity", headers=admin_headers(api, db)).json()
    assert body["ok"] is True
    assert body["transactions_checked"] == 2
    assert body["total_debits"]["amount_kobo"] == body["total_credits"]["amount_kobo"] == 70_000
    assert body["provider_cash"]["amount_kobo"] == body["owed_to_users"]["amount_kobo"] == 50_000
    assert body["unbalanced_transaction_ids"] == [] and body["negative_account_ids"] == []
    assert db.scalar(select(AuditLog.action).where(AuditLog.action == "admin.ledger_integrity_checked"))


def test_integrity_check_detects_corruption_made_outside_the_app(api: TestClient, db: Session) -> None:
    """Someone with database superuser rights switches the triggers off and writes a bad entry.
    The app's own check must notice. (session_replication_role needs a superuser; the test
    database user is one, the production app user should not be.)"""
    user = new_user(db)
    result = ledger.record_salary_receipt(db, user_id=user.id, amount_kobo=50_000, reference="salary:1")
    salary = ledger.get_salary_account(db, user.id)
    db.commit()

    db.execute(text("SET session_replication_role = replica"))  # disables triggers for this session
    db.execute(
        text(
            "INSERT INTO ledger_entries (id, transaction_id, account_id, currency, direction, amount_kobo, created_at) "
            "VALUES (:id, :txn, :acc, 'NGN', 'debit', 90000, now())"
        ),
        {"id": uuid.uuid4(), "txn": result.transaction.id, "acc": salary.id},
    )
    db.commit()
    db.execute(text("SET session_replication_role = DEFAULT"))

    body = api.get("/v1/admin/ledger/integrity", headers=admin_headers(api, db)).json()
    assert body["ok"] is False
    assert body["unbalanced_transaction_ids"] == [str(result.transaction.id)]
    assert body["negative_account_ids"] == [str(salary.id)]  # 50,000 - 90,000 < 0


def test_customers_cannot_run_the_integrity_check(api: TestClient, outbox: InMemoryEmailSender) -> None:
    assert api.get("/v1/admin/ledger/integrity").status_code == 401
    customer = signed_in_user(api, outbox)
    assert api.get("/v1/admin/ledger/integrity", headers=customer).status_code == 403
