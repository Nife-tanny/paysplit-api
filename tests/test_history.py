"""Transaction history, receipts, statements, dashboard, balances, data export (FR-21 to FR-23), stage 9."""

import csv
import io
import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AuditLog, Payout
from app.providers.types import TransferStatus
from app.services.salary_date import today_in_lagos
from tests import test_splits
from tests.helpers import PASSWORD, signed_in_user
from tests.salary_helpers import admin_headers, flw_webhook
from tests.stage4_helpers import FLW_HASH, Providers, add_beneficiary, add_wallet
from tests.test_payouts import make_due, run_worker, transfer_webhook
from tests.test_splits import NAIRA, active_rule, balance_of, fixed, pay

ada = test_splits.ada
ready = test_splits.ready

SALARY = 200_000 * NAIRA
RENT = 100_000 * NAIRA
MUM_SHARE = 50_000 * NAIRA  # 25%
TXNS = "/v1/transactions"


@pytest.fixture(autouse=True)
def flw_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FLUTTERWAVE_SECRET_HASH", FLW_HASH)


@pytest.fixture
def paid(api: TestClient, db: Session, ready: dict, providers: Providers) -> dict:
    """Ada: Rent ₦100k (wallet), Mum 25% (beneficiary). ₦200k salary arrives; Mum's transfer is pending."""
    rent = add_wallet(api, ready, "Rent")
    mum = add_beneficiary(api, ready)
    active_rule(api, ready, rent, **fixed(RENT), priority=1)
    active_rule(api, ready, mum, destination_type="beneficiary", percentage_bps=2500, priority=2)
    txn = pay(api, db, providers, SALARY)
    return {"headers": ready, "rent": rent, "mum": mum, "txn": txn}


def listing(api: TestClient, headers: dict, query: str = "") -> dict:
    response = api.get(f"{TXNS}{query}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def payout(db: Session) -> Payout:
    row = db.scalars(select(Payout)).one()
    db.rollback()
    return row


def succeed_transfer(api: TestClient, db: Session, providers: Providers) -> None:
    reference = payout(db).reference
    providers.payments.set_transfer(reference, TransferStatus.SUCCESS)
    assert transfer_webhook(api, reference).json()["outcome"] == "succeeded"


# --- History (FR-22) ------------------------------------------------------------------------


def test_history_shows_every_movement_with_type_flow_and_status(api: TestClient, paid: dict) -> None:
    body = listing(api, paid["headers"])
    rows = [(t["type"], t["flow"], t["status"], t["amount"]["amount_kobo"]) for t in body["data"]]
    # Newest first; the internal settlement bookkeeping is not shown.
    assert sorted(rows) == sorted(
        [
            ("salary_received", "in", "successful", SALARY),
            ("wallet_allocation", "internal", "successful", RENT),
            ("beneficiary_transfer", "out", "pending", MUM_SHARE),  # FR-23: pending, never "failed"
        ]
    )
    assert body["pagination"]["total"] == 3
    transfer = next(t for t in body["data"] if t["type"] == "beneficiary_transfer")
    assert transfer["destination"]["name"] == "Mum"
    assert transfer["destination"]["detail"].endswith("******0031")  # masked
    assert "0690000031" not in json.dumps(body)
    assert transfer["receipt_available"] is False


def test_history_filters_and_search(api: TestClient, paid: dict) -> None:
    h = paid["headers"]
    assert listing(api, h, "?type=salary_received")["pagination"]["total"] == 1
    assert listing(api, h, "?status=pending")["data"][0]["type"] == "beneficiary_transfer"
    assert listing(api, h, f"?wallet_id={paid['rent']['id']}")["data"][0]["type"] == "wallet_allocation"
    assert listing(api, h, f"?beneficiary_id={paid['mum']['id']}")["pagination"]["total"] == 1
    today = today_in_lagos()
    assert listing(api, h, f"?from={today}&to={today}")["pagination"]["total"] == 3
    assert listing(api, h, f"?from={today + timedelta(days=1)}")["pagination"]["total"] == 0
    assert listing(api, h, "?q=rent")["pagination"]["total"] == 1
    assert listing(api, h, "?q=%25%25")["pagination"]["total"] == 0  # "%%" is text, not a wildcard
    reference = listing(api, h, "?type=salary_received")["data"][0]["reference"]
    assert listing(api, h, f"?q={reference}")["pagination"]["total"] == 1
    assert api.get(f"{TXNS}?type=bogus", headers=h).status_code == 422


def test_a_duplicate_payment_notification_never_adds_a_row(
    api: TestClient, db: Session, paid: dict, providers: Providers
) -> None:
    reference = providers.payments.payins[paid["txn"]].reference
    assert flw_webhook(api, paid["txn"], reference).json()["outcome"] == "duplicate"
    assert listing(api, paid["headers"])["pagination"]["total"] == 3


def test_a_failed_transfer_stays_visible_with_a_reason_and_its_refund(
    api: TestClient, db: Session, ready: dict, providers: Providers
) -> None:
    admin = admin_headers(api, db)
    mum = add_beneficiary(api, ready)
    active_rule(api, ready, mum, destination_type="beneficiary", percentage_bps=2500, priority=1)
    providers.payments.transfer_mode = "failed"
    pay(api, db, providers, SALARY)
    for _ in range(2):
        make_due(db)
        run_worker(api, admin)

    rows = listing(api, ready)["data"]
    transfer = next(t for t in rows if t["type"] == "beneficiary_transfer")
    refund = next(t for t in rows if t["type"] == "reversal")
    assert (transfer["status"], refund["status"], refund["flow"]) == ("failed", "successful", "in")
    assert refund["amount"]["amount_kobo"] == MUM_SHARE
    detail = api.get(f"{TXNS}/{transfer['id']}", headers=ready).json()
    assert detail["failure_reason"] == "transfer_failed"
    assert "back in your salary account" in detail["next_step"]
    refund_detail = api.get(f"{TXNS}/{refund['id']}", headers=ready).json()
    assert refund_detail["reverses_transaction_id"] == transfer["id"]
    assert listing(api, ready, "?status=failed")["pagination"]["total"] == 1


# --- Details and receipts (FR-23) -----------------------------------------------------------


def test_transaction_details_link_back_to_the_split_rule_and_payment(api: TestClient, paid: dict) -> None:
    h = paid["headers"]
    rows = {t["type"]: t for t in listing(api, h)["data"]}
    transfer = api.get(f"{TXNS}/{rows['beneficiary_transfer']['id']}", headers=h).json()
    assert transfer["split_execution_id"] and transfer["split_rule_id"] and transfer["payout_id"]
    assert transfer["fee"]["amount_kobo"] == 0  # the user pays no fees
    assert transfer["next_step"].startswith("Waiting for the bank")
    salary = api.get(f"{TXNS}/{rows['salary_received']['id']}", headers=h).json()
    assert salary["salary_payment_id"] and salary["provider_reference"] == paid["txn"]
    assert salary["fee_paid_by_paysplit"]["amount_kobo"] >= 0


def test_receipts_only_for_successful_transactions(
    api: TestClient, db: Session, paid: dict, providers: Providers
) -> None:
    h = paid["headers"]
    rows = {t["type"]: t for t in listing(api, h)["data"]}
    transfer_id = rows["beneficiary_transfer"]["id"]
    pending = api.get(f"{TXNS}/{transfer_id}/receipt", headers=h)
    assert (pending.status_code, pending.json()["error"]["code"]) == (409, "receipt_unavailable")

    succeed_transfer(api, db, providers)
    receipt = api.get(f"{TXNS}/{transfer_id}/receipt", headers=h).json()
    assert receipt["status"] == "successful" and receipt["amount"]["amount_kobo"] == MUM_SHARE
    assert receipt["receipt_number"].startswith("PS-")
    assert receipt["destination"]["detail"].endswith("******0031")
    pdf = api.get(receipt["pdf_url"], headers=h)
    assert pdf.status_code == 200 and pdf.headers["content-type"] == "application/pdf"
    assert pdf.content.startswith(b"%PDF") and b"0690000031" not in pdf.content

    salary_receipt = api.get(f"{TXNS}/{rows['salary_received']['id']}/receipt", headers=h).json()
    assert salary_receipt["amount"]["amount_kobo"] == SALARY


def test_another_users_transactions_are_not_found(
    api: TestClient,
    paid: dict,
    outbox,  # noqa: ANN001
) -> None:
    some_id = listing(api, paid["headers"])["data"][0]["id"]
    bola = signed_in_user(api, outbox, "bola@example.com")
    assert listing(api, bola)["pagination"]["total"] == 0
    assert api.get(f"{TXNS}/{some_id}", headers=bola).status_code == 404
    assert api.get(f"{TXNS}/{some_id}/receipt", headers=bola).status_code == 404
    assert api.get(f"{TXNS}/{some_id}/receipt.pdf", headers=bola).status_code == 404
    today = today_in_lagos()
    other_wallet = api.get(f"/v1/statements?from={today}&to={today}&wallet_id={paid['rent']['id']}", headers=bola)
    assert other_wallet.status_code == 404
    for path in (TXNS, "/v1/dashboard", "/v1/balances", f"/v1/statements?from={today}&to={today}"):
        assert api.get(path).status_code == 401


# --- Statements -------------------------------------------------------------------------------


def test_statement_reconciles_with_a_running_balance(api: TestClient, db: Session, paid: dict) -> None:
    today = today_in_lagos()
    body = api.get(f"/v1/statements?from={today}&to={today}", headers=paid["headers"]).json()
    assert body["reconciles"] is True
    assert body["opening_balance"]["amount_kobo"] == 0
    assert body["total_in"]["amount_kobo"] == SALARY
    assert body["total_out"]["amount_kobo"] == RENT + MUM_SHARE
    assert body["closing_balance"]["amount_kobo"] == balance_of(db) == SALARY - RENT - MUM_SHARE
    assert body["lines"][-1]["balance"]["amount_kobo"] == body["closing_balance"]["amount_kobo"]

    wallet = api.get(
        f"/v1/statements?from={today}&to={today}&wallet_id={paid['rent']['id']}", headers=paid["headers"]
    ).json()
    assert (wallet["account"], wallet["closing_balance"]["amount_kobo"]) == ("Wallet: Rent", RENT)

    # A period before any activity: opening = closing = 0, no lines.
    earlier = api.get(
        f"/v1/statements?from={today - timedelta(days=30)}&to={today - timedelta(days=1)}", headers=paid["headers"]
    ).json()
    assert (earlier["lines"], earlier["closing_balance"]["amount_kobo"]) == ([], 0)
    # Tomorrow's statement opens with today's closing balance.
    later = api.get(
        f"/v1/statements?from={today + timedelta(days=1)}&to={today + timedelta(days=2)}", headers=paid["headers"]
    ).json()
    assert later["opening_balance"] == body["closing_balance"]


def test_statement_csv_and_pdf_downloads(api: TestClient, db: Session, ready: dict, providers: Providers) -> None:
    sneaky = add_wallet(api, ready, "=HYPERLINK(1)")  # a formula as a wallet name
    active_rule(api, ready, sneaky, **fixed(RENT), priority=1)
    pay(api, db, providers, SALARY)
    today = today_in_lagos()
    response = api.get(f"/v1/statements?from={today}&to={today}&format=csv", headers=ready)
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/csv")
    assert "attachment" in response.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(response.text)))
    header_at = rows.index(next(r for r in rows if r and r[0] == "date_lagos"))
    lines = [r for r in rows[header_at + 1 :] if r and r[0][:2] == "20"]
    assert len(lines) == 2
    allocation = next(r for r in lines if r[2] == "wallet_allocation")
    assert allocation[3] == "Allocated to wallet: =HYPERLINK(1)"  # doesn't start with "=": already safe
    assert allocation[5] == "'=HYPERLINK(1)"  # the destination cell would: an apostrophe makes it plain text
    assert ["closing_balance_ngn", "100000.00"] in rows  # ₦200,000 - ₦100,000, written without a float
    pdf = api.get(f"/v1/statements?from={today}&to={today}&format=pdf", headers=ready)
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")


def test_statement_period_rules(api: TestClient, ada: dict) -> None:
    today = today_in_lagos()
    backwards = api.get(f"/v1/statements?from={today}&to={today - timedelta(days=1)}", headers=ada)
    assert (backwards.status_code, backwards.json()["error"]["code"]) == (422, "invalid_period")
    too_long = api.get(f"/v1/statements?from={today - timedelta(days=400)}&to={today}", headers=ada)
    assert (too_long.status_code, too_long.json()["error"]["code"]) == (422, "period_too_long")
    empty = api.get(f"/v1/statements?from={today}&to={today}", headers=ada).json()
    assert empty["reconciles"] and empty["lines"] == []
    assert api.get(f"/v1/statements?from={today}&to={today}&format=xml", headers=ada).status_code == 422


# --- Dashboard and balances (FR-21) ------------------------------------------------------------


def test_new_user_dashboard_prompts_the_next_setup_step(api: TestClient, ada: dict) -> None:
    body = api.get("/v1/dashboard", headers=ada).json()
    codes = [p["code"] for p in body["prompts"]]
    assert codes[0] == "profile_incomplete"
    assert "salary_date_missing" in codes and "no_active_rules" in codes
    assert body["salary_account"]["status"] == "not_created"
    assert (body["run_now_available"], body["run_now_reason"]) == (False, "verification_required")
    assert body["balances"]["total"]["amount_kobo"] == 0
    assert body["next_expected_salary_date"] is None


def test_dashboard_separates_income_allocations_and_transfers(
    api: TestClient, db: Session, paid: dict, providers: Providers
) -> None:
    h = paid["headers"]
    assert api.put("/v1/me/salary-date", json={"day_of_month": 25}, headers=h).status_code == 200
    body = api.get("/v1/dashboard", headers=h).json()
    month = body["this_month"]
    assert month["salary_received"]["amount_kobo"] == SALARY  # wallet moves are not income
    assert month["allocated_to_wallets"]["amount_kobo"] == RENT
    assert month["sent_to_beneficiaries"]["amount_kobo"] == 0  # pending is not "sent"
    balances = body["balances"]
    assert balances["in_transit"]["amount_kobo"] == MUM_SHARE
    assert balances["wallets_total"]["amount_kobo"] == RENT
    assert balances["salary_account"]["amount_kobo"] == SALARY - RENT - MUM_SHARE
    assert balances["total"]["amount_kobo"] == SALARY  # nothing lost or created
    assert body["salary_account"]["account_number"]  # copyable (FR-21)
    assert body["expected_date_is_estimate"] is True and body["next_expected_salary_date"]
    assert body["prompts"] == []
    assert body["run_now_available"] is True  # ₦50,000 is unallocated
    assert len(body["recent_splits"]) == 1 and len(body["recent_transactions"]) == 3

    succeed_transfer(api, db, providers)
    after = api.get("/v1/dashboard", headers=h).json()
    assert after["this_month"]["sent_to_beneficiaries"]["amount_kobo"] == MUM_SHARE
    assert after["balances"]["in_transit"]["amount_kobo"] == 0
    assert after["balances"]["total"]["amount_kobo"] == SALARY - MUM_SHARE  # Mum has it now
    assert api.get("/v1/balances", headers=h).json() == after["balances"]


# --- Data export ---------------------------------------------------------------------------------


def test_data_export_needs_the_password_and_contains_no_secrets(
    api: TestClient,
    db: Session,
    paid: dict,
    outbox,  # noqa: ANN001
) -> None:
    h = paid["headers"]
    wrong = api.post("/v1/me/export", json={"password": "not-it-at-all"}, headers=h)
    assert (wrong.status_code, wrong.json()["error"]["code"]) == (403, "password_incorrect")
    response = api.post("/v1/me/export", json={"password": PASSWORD}, headers=h)
    assert response.status_code == 200, response.text
    assert "attachment" in response.headers["content-disposition"]
    assert response.headers["cache-control"] == "no-store"
    data = response.json()
    for section in ("profile", "salary_account", "wallets", "beneficiaries", "split_rules", "salary_payments",
                    "split_executions", "transfers", "transactions", "sessions", "activity_log"):  # fmt: skip
        assert section in data, section
    assert data["profile"]["email"] == "ada@example.com"
    assert len(data["transactions"]) == 3 and len(data["split_executions"]) == 1
    text = response.text
    assert "password_hash" not in text and "$argon2" not in text and "refresh_token" not in text
    assert "12345678901" not in text  # the test NIN used to open the salary account is never stored
    actions = list(db.scalars(select(AuditLog.action).where(AuditLog.action == "user.data_exported")).all())
    db.rollback()
    assert actions == ["user.data_exported"]

    bola = signed_in_user(api, outbox, "bola@example.com")
    theirs = api.post("/v1/me/export", json={"password": PASSWORD}, headers=bola).json()
    assert theirs["transactions"] == [] and theirs["profile"]["email"] == "bola@example.com"


def test_data_export_is_rate_limited(api: TestClient, ada: dict) -> None:
    codes = [api.post("/v1/me/export", json={"password": PASSWORD}, headers=ada).status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]
