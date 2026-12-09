"""Salary account, pay-in webhook and admin pay-in (FR-07, FR-32), stage 5."""

import threading

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.models import AuditLog, SalaryAccount, SalaryPayment, User
from app.models.ledger import AccountType
from app.providers.types import PayinStatus
from app.services import ledger, salary_accounts
from tests.salary_helpers import FAKE_NIN, admin_headers, approve_with_identity, flw_webhook
from tests.stage4_helpers import Providers, user

ACCOUNT = "/v1/salary-account"
PAYINS = "/v1/admin/salary-payins"


@pytest.fixture
def ada(api: TestClient, outbox, providers: Providers, fake_kyc) -> dict[str, str]:  # noqa: ANN001
    return user(api, outbox)


@pytest.fixture
def ready(api: TestClient, db: Session, ada: dict, fake_kyc) -> dict:  # noqa: ANN001
    """Ada is verified and has an active salary account."""
    approve_with_identity(db, fake_kyc)
    body = api.post(ACCOUNT, headers=ada).json()
    assert body["status"] == "active"
    return body


def account_reference(db: Session) -> str:
    return db.scalar(select(SalaryAccount.reference))


def salary_balance(db: Session, email: str = "ada@example.com") -> int:
    user_id = db.scalar(select(User.id).where(User.email == email))
    try:
        return ledger.balance(db, ledger.get_salary_account(db, user_id).id)
    finally:
        # get_salary_account may INSERT the account row: end this test session's transaction so
        # the API's own requests aren't left waiting on our uncommitted row.
        db.rollback()


# --- Salary account ---


def test_status_before_creation_explains_the_next_step(api: TestClient, ada: dict) -> None:
    body = api.get(ACCOUNT, headers=ada).json()
    assert body["status"] == "not_created" and "POST /v1/salary-account" in body["next_step"]


def test_creation_needs_kyc(api: TestClient, db: Session, ada: dict, providers: Providers) -> None:
    response = api.post(ACCOUNT, headers=ada)
    assert (response.status_code, response.json()["error"]["code"]) == (403, "profile_incomplete")
    from tests.stage4_helpers import approve_kyc

    approve_kyc(db, status="in_progress")
    assert api.post(ACCOUNT, headers=ada).json()["error"]["code"] == "kyc_required"
    assert providers.payments.account_calls == []


def test_create_with_didit_nin_never_stores_the_number(
    api: TestClient,
    db: Session,
    ada: dict,
    providers: Providers,
    fake_kyc,  # noqa: ANN001
) -> None:
    approve_with_identity(db, fake_kyc)
    response = api.post(ACCOUNT, headers=ada)
    body = response.json()
    assert response.status_code == 201
    assert (body["status"], body["account_number"], body["bank_name"], body["identity_type"]) == (
        "active",
        "0067100155",
        "Mock Bank",
        "nin",
    )
    assert body["sandbox_identity"] is False and body["account_name"] == "Ada Obi"
    # The provider received the NIN, as a NIN...
    assert [(c["id_type"].value, c["number"]) for c in providers.payments.account_calls] == [("nin", FAKE_NIN)]
    # ...but it is nowhere in PaySplit's database.
    for table in ("salary_accounts", "audit_logs", "users", "kyc_verifications", "webhook_events"):
        dump = db.execute(text(f"SELECT CAST(t.* AS text) FROM {table} t")).scalars().all()  # noqa: S608
        assert not any(FAKE_NIN in row for row in dump), table


def test_second_call_returns_the_same_account(api: TestClient, ready: dict, ada: dict, providers: Providers) -> None:
    again = api.post(ACCOUNT, headers=ada)
    assert again.status_code == 200 and again.json()["account_number"] == ready["account_number"]
    assert len(providers.payments.account_calls) == 1  # never a second account at the provider


def test_concurrent_creation_opens_one_account(
    api: TestClient,
    db: Session,
    ada: dict,
    providers: Providers,
    fake_kyc,  # noqa: ANN001
) -> None:
    approve_with_identity(db, fake_kyc)
    barrier, codes = threading.Barrier(4), []

    def go() -> None:
        barrier.wait()
        codes.append(api.post(ACCOUNT, headers=ada).status_code)

    threads = [threading.Thread(target=go) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(providers.payments.account_calls) == 1
    assert codes.count(201) == 1 and set(codes) <= {201, 200, 409}
    assert db.scalar(select(func.count()).select_from(SalaryAccount)) == 1


def test_no_number_from_didit_asks_to_reverify_with_bvn(
    api: TestClient,
    db: Session,
    ada: dict,
    providers: Providers,
    fake_kyc,  # noqa: ANN001
) -> None:
    approve_with_identity(db, fake_kyc, identity=False)
    response = api.post(ACCOUNT, headers=ada)
    assert (response.status_code, response.json()["error"]["code"]) == (409, "reverify_with_bvn")
    body = api.get(ACCOUNT, headers=ada).json()
    assert (body["status"], body["failure_reason"]) == ("failed", "reverify_with_bvn")
    assert providers.payments.account_calls == []


def test_sandbox_test_nin_is_used_only_when_configured_and_labelled(
    api: TestClient,
    db: Session,
    ada: dict,
    providers: Providers,
    fake_kyc,
    monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
) -> None:
    approve_with_identity(db, fake_kyc, identity=False)
    settings = Settings(environment="test", sandbox_test_nin="22222222222")
    monkeypatch.setattr(salary_accounts, "get_settings", lambda: settings)
    body = api.post(ACCOUNT, headers=ada).json()
    assert (body["status"], body["sandbox_identity"]) == ("active", True)
    assert providers.payments.account_calls[0]["number"] == "22222222222"
    log = db.scalars(select(AuditLog).where(AuditLog.action == "salary_account.created")).one()
    assert log.details["identity_source"] == "sandbox_test_number"


def test_sandbox_test_nin_is_ignored_with_live_keys(
    api: TestClient,
    db: Session,
    ada: dict,
    providers: Providers,
    fake_kyc,
    monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
) -> None:
    approve_with_identity(db, fake_kyc, identity=False)
    monkeypatch.setattr(salary_accounts, "get_settings", lambda: Settings(environment="test", sandbox_test_nin="2"))
    monkeypatch.setattr(type(providers.payments), "is_test_mode", property(lambda self: False))
    assert api.post(ACCOUNT, headers=ada).json()["error"]["code"] == "reverify_with_bvn"


def test_provider_outage_fails_cleanly_and_retry_uses_a_new_reference(
    api: TestClient,
    db: Session,
    ada: dict,
    providers: Providers,
    fake_kyc,  # noqa: ANN001
) -> None:
    approve_with_identity(db, fake_kyc)
    providers.payments.account_fail = True
    response = api.post(ACCOUNT, headers=ada)
    assert (response.status_code, response.json()["error"]["code"]) == (503, "salary_account_provider_unavailable")
    assert api.get(ACCOUNT, headers=ada).json()["status"] == "failed"

    providers.payments.account_fail = False
    assert api.post(ACCOUNT, headers=ada).json()["status"] == "active"
    references = [c["reference"] for c in providers.payments.account_calls]
    assert len(references) == 2 and references[0] != references[1]


# --- Pay-in webhook ---


def test_webhook_credits_the_verified_amount_once(
    api: TestClient, db: Session, ready: dict, ada: dict, providers: Providers
) -> None:
    txn = providers.payments.add_payin(account_reference(db), 25_000_000)  # ₦250,000 really arrived
    response = flw_webhook(api, txn, account_reference(db), amount=99_999_999)  # the body lies
    assert response.json()["outcome"] == "credited"
    assert salary_balance(db) == 25_000_000  # the verify API's amount, not the body's

    payment = db.scalars(select(SalaryPayment)).one()
    assert (payment.status, payment.source, payment.fee_kobo, payment.split_eligible) == (
        "confirmed",
        "virtual_account",
        2101,
        True,
    )
    report = ledger.check_integrity(db)
    assert report.ok and report.provider_fees_kobo == 2101
    assert report.provider_cash_kobo == 25_000_000 - 2101  # cash = what the provider actually settled

    listed = api.get("/v1/salary-payments", headers=ada).json()["data"]
    assert listed[0]["amount"]["amount_kobo"] == 25_000_000 and listed[0]["status"] == "confirmed"


def test_duplicate_webhooks_never_double_credit(api: TestClient, db: Session, ready: dict, providers: Providers):
    txn = providers.payments.add_payin(account_reference(db), 10_000_000)
    assert flw_webhook(api, txn, account_reference(db)).json()["outcome"] == "credited"
    assert flw_webhook(api, txn, account_reference(db)).json()["outcome"] == "duplicate"
    assert salary_balance(db) == 10_000_000


def test_concurrent_duplicate_webhooks_credit_once(api: TestClient, db: Session, ready: dict, providers: Providers):
    txn = providers.payments.add_payin(account_reference(db), 10_000_000)
    barrier, outcomes = threading.Barrier(5), []

    def deliver() -> None:
        barrier.wait()
        outcomes.append(flw_webhook(api, txn, account_reference(db)).json()["outcome"])

    threads = [threading.Thread(target=deliver) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(outcomes) == ["credited", "duplicate", "duplicate", "duplicate", "duplicate"]
    assert salary_balance(db) == 10_000_000
    assert db.scalar(select(func.count()).select_from(SalaryPayment)) == 1


def test_two_different_payments_both_count(api: TestClient, db: Session, ready: dict, providers: Providers) -> None:
    for amount in (10_000_000, 5_000_000):
        txn = providers.payments.add_payin(account_reference(db), amount)
        assert flw_webhook(api, txn, account_reference(db)).json()["outcome"] == "credited"
    assert salary_balance(db) == 15_000_000


@pytest.mark.parametrize("secret", [None, "wrong-hash"])
def test_webhook_without_the_right_hash_is_rejected(
    api: TestClient, db: Session, ready: dict, providers: Providers, secret: str | None
) -> None:
    txn = providers.payments.add_payin(account_reference(db), 10_000_000)
    assert flw_webhook(api, txn, account_reference(db), secret=secret).status_code == 401
    assert salary_balance(db) == 0


def test_webhook_with_no_hash_configured_asks_for_retry(api: TestClient) -> None:
    # The real adapter without FLUTTERWAVE_SECRET_HASH: 503 so Flutterwave retries after we fix config.
    assert flw_webhook(api, "1", "psva_x").status_code == 503


def test_failed_or_unknown_payments_credit_nothing(api: TestClient, db: Session, ready: dict, providers: Providers):
    failed = providers.payments.add_payin(account_reference(db), 10_000_000, PayinStatus.FAILED)
    assert flw_webhook(api, failed, account_reference(db), status="failed").json()["outcome"] == "failed"
    stranger = providers.payments.add_payin("psva_someone_else_1", 10_000_000)
    assert flw_webhook(api, stranger, "psva_someone_else_1").json()["outcome"] == "unmatched"
    assert salary_balance(db) == 0
    assert db.scalar(select(func.count()).select_from(SalaryPayment)) == 0


def test_verify_outage_returns_503_and_a_retry_still_credits(
    api: TestClient, db: Session, ready: dict, providers: Providers
) -> None:
    txn = providers.payments.add_payin(account_reference(db), 10_000_000)
    providers.payments.verify_fail = True
    assert flw_webhook(api, txn, account_reference(db)).status_code == 503
    providers.payments.verify_fail = False
    assert flw_webhook(api, txn, account_reference(db)).json()["outcome"] == "credited"  # not wrongly a "duplicate"


def test_over_limit_payin_is_credited_but_held(api: TestClient, db: Session, ready: dict, providers: Providers):
    txn = providers.payments.add_payin(account_reference(db), 2_500_000_000)  # ₦25m > ₦20m limit
    assert flw_webhook(api, txn, account_reference(db)).json()["outcome"] == "credited"
    payment = db.scalars(select(SalaryPayment)).one()
    assert (payment.split_eligible, payment.hold_reason) == (False, "over_payin_limit")
    assert salary_balance(db) == 2_500_000_000


def test_user_b_never_sees_user_a_salary(api: TestClient, outbox, db: Session, ready: dict, providers: Providers):  # noqa: ANN001
    txn = providers.payments.add_payin(account_reference(db), 10_000_000)
    flw_webhook(api, txn, account_reference(db))
    bola = user(api, outbox, "bola@example.com")
    assert api.get(ACCOUNT, headers=bola).json()["status"] == "not_created"
    assert api.get("/v1/salary-payments", headers=bola).json()["data"] == []


# --- Admin pay-in (FR-32) ---


def start(api: TestClient, headers: dict, user_id: str, amount: int = 25_000_000, key: str = "key-00000001"):  # noqa: ANN201
    return api.post(
        PAYINS, json={"user_id": user_id, "amount_kobo": amount}, headers={**headers, "Idempotency-Key": key}
    )


def ada_id(db: Session) -> str:
    return str(db.scalar(select(User.id).where(User.email == "ada@example.com")))


def test_admin_payin_end_to_end_with_idempotency(api: TestClient, db: Session, ready: dict, providers: Providers):
    admin = admin_headers(api, db)
    started = start(api, admin, ada_id(db))
    assert started.status_code == 202 and started.json()["status"] == "pending"
    assert salary_balance(db) == 0  # nothing is credited until the provider confirms

    replay = start(api, admin, ada_id(db))  # same key, same body: same pay-in, no second charge
    assert replay.status_code == 200 and replay.json()["id"] == started.json()["id"]
    assert len(providers.payments.payins) == 1
    reused = start(api, admin, ada_id(db), amount=1_000)
    assert (reused.status_code, reused.json()["error"]["code"]) == (409, "idempotency_key_reused")

    checked = api.post(f"{PAYINS}/{started.json()['id']}/check", headers=admin).json()
    assert (checked["status"], checked["outcome"], checked["confirmed_by"]) == ("confirmed", "credited", "admin_check")
    assert salary_balance(db) == 25_000_000

    # The webhook for the same payment arrives later: recognised, not credited again.
    txn = checked["provider_transaction_id"]
    assert flw_webhook(api, txn, checked["reference"]).json()["outcome"] == "duplicate"
    assert api.post(f"{PAYINS}/{started.json()['id']}/check", headers=admin).json()["outcome"] == "duplicate"
    assert salary_balance(db) == 25_000_000
    actions = set(db.scalars(select(AuditLog.action)).all())
    assert {"admin.salary_payin_started", "admin.salary_payin_checked", "salary.received"} <= actions


def test_admin_payin_webhook_credits_the_user(api: TestClient, db: Session, ready: dict, providers: Providers):
    admin = admin_headers(api, db)
    started = start(api, admin, ada_id(db)).json()
    txn = next(iter(providers.payments.payins))
    assert flw_webhook(api, txn, started["reference"]).json()["outcome"] == "credited"
    assert salary_balance(db) == 25_000_000


def test_admin_payin_only_to_verified_users_with_an_account(
    api: TestClient,
    outbox,
    db: Session,
    ada: dict,
    providers: Providers,
    fake_kyc,  # noqa: ANN001
) -> None:
    admin = admin_headers(api, db)
    assert start(api, admin, ada_id(db)).json()["error"]["code"] == "user_not_verified"
    approve_with_identity(db, fake_kyc)
    assert start(api, admin, ada_id(db), key="key-00000002").json()["error"]["code"] == "no_salary_account"
    api.post(ACCOUNT, headers=ada)
    over = start(api, admin, ada_id(db), amount=2_000_000_001, key="key-00000003")
    assert (over.status_code, over.json()["error"]["code"]) == (422, "over_payin_limit")
    missing = api.post(PAYINS, json={"user_id": ada_id(db), "amount_kobo": 100}, headers=admin)
    assert missing.status_code == 422  # Idempotency-Key header is required
    assert providers.payments.payins == {}


def test_admin_payin_needs_an_admin_token(api: TestClient, db: Session, ready: dict, ada: dict) -> None:
    assert start(api, ada, ada_id(db)).status_code == 403  # a customer token
    assert api.post(PAYINS, json={}).status_code == 401
    assert api.get(PAYINS, headers=ada).status_code == 403


def test_admin_payin_is_refused_with_live_keys(api: TestClient, db: Session, ready: dict, providers: Providers):
    providers.payments.test_mode = False
    answer = start(api, admin_headers(api, db), ada_id(db))
    assert answer.status_code == 409
    assert answer.json()["error"]["code"] == "admin_payin_test_mode_only"
    assert db.scalar(select(func.count()).select_from(SalaryPayment)) == 0


def test_uncertain_charge_stays_pending_until_checked(api: TestClient, db: Session, ready: dict, providers: Providers):
    admin = admin_headers(api, db)
    providers.payments.charge_fail = True
    failed = start(api, admin, ada_id(db))
    assert (failed.status_code, failed.json()["error"]["code"]) == (503, "provider_unavailable")
    payment_id = failed.json()["error"]["details"]["payment_id"]
    checked = api.post(f"{PAYINS}/{payment_id}/check", headers=admin).json()
    assert (checked["status"], checked["outcome"]) == ("pending", "not_found_at_provider")  # too new to give up
    assert salary_balance(db) == 0


def test_ledger_has_a_provider_fees_account_type() -> None:
    assert AccountType.PROVIDER_FEES.normal_side.value == "debit" and AccountType.PROVIDER_FEES.is_system
