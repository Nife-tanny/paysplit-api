"""Beneficiary payouts: sending, retries, transfer webhooks, reconciliation (FR-18, FR-20, FR-23, FR-27, FR-28).

The fake provider (tests/stage4_helpers.FakePayments) keeps its own record of transfers by
reference and refuses a duplicate reference, like Flutterwave. Each test drives it into one
situation: success, failure, timeouts, a missing proxy, contradicting answers.
"""

import json
import threading
from datetime import timedelta

import anyio
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.db.base import utcnow
from app.db.session import get_sessionmaker
from app.models import AuditLog, Payout, PayoutAttempt, SplitAllocation, SplitExecution, User
from app.providers.types import TransferStatus
from app.services import ledger, payouts
from tests import test_splits
from tests.salary_helpers import admin_headers
from tests.stage4_helpers import FLW_HASH, Providers, add_beneficiary
from tests.test_splits import NAIRA, active_rule, balance_of, pay

# Reuse the stage 6 fixtures: Ada signed in (`ada`), verified with an active salary account (`ready`).
ada = test_splits.ada
ready = test_splits.ready

PAYOUTS = "/v1/payouts"
SALARY = 200_000 * NAIRA
MUM_SHARE = 50_000 * NAIRA  # 25% of the salary


@pytest.fixture
def mum(api: TestClient, ready: dict) -> dict:
    """Ada's only active rule: 25% of her salary to Mum (a beneficiary)."""
    beneficiary = add_beneficiary(api, ready)
    active_rule(api, ready, beneficiary, destination_type="beneficiary", percentage_bps=2500, priority=1)
    return beneficiary


def the_payout(db: Session) -> Payout:
    payout = db.scalars(select(Payout)).one()
    db.rollback()
    return payout


def attempts(db: Session) -> list[PayoutAttempt]:
    rows = list(db.scalars(select(PayoutAttempt).order_by(PayoutAttempt.sequence)).all())
    db.rollback()
    return rows


def execution(db: Session) -> SplitExecution:
    row = db.scalars(select(SplitExecution)).one()
    db.rollback()
    return row


def make_due(db: Session, minutes_ago: int = 0) -> None:
    """Pretend the wait is over (instead of sleeping for minutes in a test)."""
    db.execute(update(Payout).where(Payout.next_action_at.is_not(None)).values(next_action_at=utcnow()))
    if minutes_ago:
        db.execute(update(PayoutAttempt).values(created_at=utcnow() - timedelta(minutes=minutes_ago)))
    db.commit()


def run_worker(api: TestClient, admin: dict) -> dict:
    response = api.post("/v1/admin/payouts/run-due", headers=admin)
    assert response.status_code == 200, response.text
    return response.json()


def transfer_webhook(api: TestClient, reference: str, status: str = "SUCCESSFUL", transfer_id: int = 555):  # noqa: ANN201
    body = {
        "event": "transfer.completed",
        "event.type": "Transfer",
        "data": {
            "id": transfer_id,
            "reference": reference,
            "status": status,
            "amount": 1,  # the body is never trusted: the provider is asked
            "account_number": "0690000031",
            "fullname": "Forrest Green",
            "created_at": "2026-12-09T15:00:00.000Z",
        },
    }
    return api.post(
        "/webhooks/flutterwave",
        content=json.dumps(body),
        headers={"content-type": "application/json", "verif-hash": FLW_HASH},
    )


@pytest.fixture(autouse=True)
def flw_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FLUTTERWAVE_SECRET_HASH", FLW_HASH)


# --- The happy path ---------------------------------------------------------------------------


def test_split_sends_the_transfer_and_a_confirmed_webhook_settles_it(
    api: TestClient, db: Session, ready: dict, mum: dict, providers: Providers
) -> None:
    pay(api, db, providers, SALARY)

    # The worker ran right after the split: one transfer, our reference, the copied instruction.
    fake = providers.payments
    assert len(fake.transfer_calls) == 1
    sent = fake.transfer_calls[0]
    payout = the_payout(db)
    assert (sent.reference, sent.amount.amount_minor, sent.bank_code) == (payout.reference, MUM_SHARE, "044")
    assert payout.reference.startswith("psout_")
    assert (payout.status, payout.attempt_count) == ("pending", 1)
    assert [a.outcome for a in attempts(db)] == ["accepted"]
    assert execution(db).status == "pending"

    # Flutterwave finishes it and calls us.
    fake.set_transfer(payout.reference, TransferStatus.SUCCESS)
    answer = transfer_webhook(api, payout.reference + "_PMCKDU_1")  # test-mode suffix is stripped
    assert answer.json()["outcome"] == "succeeded"

    payout = the_payout(db)
    assert (payout.status, payout.fee_kobo, payout.next_action_at) == ("success", 1075, None)
    run = execution(db)
    assert (run.status, run.allocated_to_beneficiaries_kobo) == ("successful", MUM_SHARE)
    assert run.completed_at is not None
    assert balance_of(db) == SALARY - MUM_SHARE
    report = ledger.check_integrity(db)
    db.rollback()
    assert report.ok, report
    assert report.provider_fees_kobo == fake.fee_kobo + 1075  # pay-in fee + transfer fee, both PaySplit's

    # The same webhook again: answered "duplicate" without asking Flutterwave (saves a proxy request).
    checks_before = len(fake.verify_transfer_calls)
    assert transfer_webhook(api, payout.reference).json()["outcome"] == "duplicate"
    assert len(fake.verify_transfer_calls) == checks_before


def test_split_breakdown_and_user_endpoints_show_the_transfer(
    api: TestClient, db: Session, ready: dict, mum: dict, providers: Providers
) -> None:
    pay(api, db, providers, SALARY)
    run_id = execution(db).id
    allocation = api.get(f"/v1/splits/{run_id}", headers=ready).json()["allocations"][0]
    assert allocation["status"] == "pending"
    assert allocation["transfer"]["status"] == "pending"
    assert allocation["transfer"]["attempts"] == 1

    listed = api.get(PAYOUTS, headers=ready).json()
    assert listed["pagination"]["total"] == 1
    item = listed["data"][0]
    assert item["destination"]["account_number_masked"] == "******0031"
    assert "0690000031" not in json.dumps(listed)  # full account numbers are never returned
    assert item["status_label"].startswith("Pending")  # FR-23: never shown as failed while unsure
    detail = api.get(f"{PAYOUTS}/{item['id']}", headers=ready).json()
    assert [(a["action"], a["attempt_number"], a["outcome"]) for a in detail["attempts_log"]] == [
        ("send", 1, "accepted")
    ]
    assert detail["split_allocation_id"] == str(db.scalar(select(SplitAllocation.id)))
    db.rollback()
    assert api.get(PAYOUTS, params={"status": "success"}, headers=ready).json()["pagination"]["total"] == 0


def test_a_webhook_body_is_never_trusted(
    api: TestClient, db: Session, ready: dict, mum: dict, providers: Providers
) -> None:
    pay(api, db, providers, SALARY)
    payout = the_payout(db)
    # A webhook claims success, but Flutterwave itself still says pending: nothing changes.
    assert transfer_webhook(api, payout.reference, "SUCCESSFUL").json()["outcome"] == "pending"
    assert the_payout(db).status == "pending"
    # A webhook for a reference we never created is recorded as unmatched (200, so it isn't retried forever).
    assert transfer_webhook(api, "psout_not_ours", transfer_id=556).json()["outcome"] == "unmatched"
    # And without the secret hash it is refused.
    forged = api.post("/webhooks/flutterwave", content=b"{}", headers={"content-type": "application/json"})
    assert forged.status_code == 401


def test_webhook_answers_503_when_the_provider_cannot_be_asked(
    api: TestClient, db: Session, ready: dict, mum: dict, providers: Providers
) -> None:
    pay(api, db, providers, SALARY)
    payout = the_payout(db)
    providers.payments.set_transfer(payout.reference, TransferStatus.SUCCESS)
    providers.payments.verify_transfer_fail = True
    assert transfer_webhook(api, payout.reference).status_code == 503  # Flutterwave will send it again
    assert the_payout(db).status == "pending"
    providers.payments.verify_transfer_fail = False
    assert transfer_webhook(api, payout.reference).json()["outcome"] == "succeeded"  # the retry is not a "duplicate"


# --- Failures, retries and reversals ------------------------------------------------------------


def test_failed_transfers_retry_with_new_references_then_reverse(
    api: TestClient, db: Session, ready: dict, mum: dict, providers: Providers
) -> None:
    admin = admin_headers(api, db)
    providers.payments.transfer_mode = "failed"
    pay(api, db, providers, SALARY)

    payout = the_payout(db)
    assert (payout.status, payout.attempt_count, payout.last_error_code) == ("retrying", 1, "transfer_failed")
    assert payout.next_action_at > utcnow()  # waits before retrying
    assert execution(db).status == "pending"  # FR-23: a retry is not a failure
    assert run_worker(api, admin)["claimed"] == 0  # not due yet

    make_due(db)
    run_worker(api, admin)
    assert the_payout(db).status == "retrying"
    make_due(db)
    assert run_worker(api, admin)["outcomes"] == {"failed": 1}

    refs = [call.reference for call in providers.payments.transfer_calls]
    base = payout.reference
    assert refs == [base, f"{base}_r2", f"{base}_r3"]  # a new reference only after a confirmed failure
    payout = the_payout(db)
    assert (payout.status, payout.attempt_count, payout.next_action_at) == ("failed", 3, None)
    assert payout.reversal_ledger_transaction_id is not None
    sends = [(a.attempt_number, a.outcome) for a in attempts(db)]
    assert sends == [(1, "failed"), (2, "failed"), (3, "failed")]  # every attempt recorded (FR-28)

    # The money is back in the salary account through a reversal entry (FR-27), not an edit.
    assert balance_of(db) == SALARY
    allocation = db.scalars(select(SplitAllocation)).one()
    run = execution(db)
    assert (allocation.status, allocation.allocated_kobo) == ("failed", 0)
    assert (run.status, run.allocated_to_beneficiaries_kobo) == ("failed", 0)
    report = ledger.check_integrity(db)
    db.rollback()
    assert report.ok
    actions = set(db.scalars(select(AuditLog.action)).all())
    db.rollback()
    assert {"payout.sent", "payout.retry_scheduled", "payout.failed"} <= actions

    # Run Now can use the returned money again.
    assert api.post("/v1/splits/run-now/preview", headers=ready).json()["available"]["amount_kobo"] == SALARY


def test_a_timeout_is_checked_before_any_retry(
    api: TestClient, db: Session, ready: dict, mum: dict, providers: Providers
) -> None:
    admin = admin_headers(api, db)
    fake = providers.payments
    fake.transfer_mode = "timeout_created"  # Flutterwave created it, but we never got the answer
    pay(api, db, providers, SALARY)
    assert the_payout(db).status == "pending"
    assert [a.outcome for a in attempts(db)] == ["uncertain"]

    make_due(db)
    assert run_worker(api, admin)["outcomes"] == {"pending": 1}
    assert len(fake.transfer_calls) == 1  # asked, did NOT send again (FR-18, FR-28)
    assert [(a.action, a.outcome) for a in attempts(db)] == [("send", "accepted"), ("status_check", "pending")]

    fake.set_transfer(the_payout(db).reference, TransferStatus.SUCCESS)
    make_due(db)
    assert run_worker(api, admin)["outcomes"] == {"succeeded": 1}
    assert len(fake.transfer_calls) == 1
    assert the_payout(db).status == "success"


def test_a_lost_transfer_is_resent_with_the_same_reference(
    api: TestClient, db: Session, ready: dict, mum: dict, providers: Providers
) -> None:
    admin = admin_headers(api, db)
    fake = providers.payments
    fake.transfer_mode = "timeout_lost"  # no answer, and Flutterwave never got it
    pay(api, db, providers, SALARY)

    make_due(db)
    assert run_worker(api, admin)["outcomes"] == {"not_found_yet": 1}  # too early to believe "not found"
    make_due(db, minutes_ago=6)
    assert run_worker(api, admin)["outcomes"] == {"resend_scheduled": 1}

    fake.transfer_mode = "pending"
    run_worker(api, admin)
    refs = [call.reference for call in fake.transfer_calls]
    assert refs == [refs[0], refs[0]]  # same reference: Flutterwave would refuse it if it had the first
    payout = the_payout(db)
    assert (payout.status, payout.attempt_count) == ("pending", 2)


def test_a_resend_of_a_reference_the_provider_already_has_never_pays_twice(
    api: TestClient, db: Session, ready: dict, mum: dict, providers: Providers
) -> None:
    """Belt and braces: even if our records were wrong, the provider refuses the duplicate reference."""
    fake = providers.payments
    pay(api, db, providers, SALARY)
    payout = the_payout(db)
    request = fake.transfer_calls[0]
    with pytest.raises(Exception, match="already has this reference"):
        anyio.run(fake.transfer, request)
    assert len(fake.transfers) == 1
    assert payout.status == "pending"


def test_missing_proxy_fails_clearly_and_returns_the_money(
    api: TestClient, db: Session, ready: dict, mum: dict, providers: Providers
) -> None:
    admin = admin_headers(api, db)
    fake = providers.payments
    fake.transfer_mode, fake.not_sent_code = "not_sent", "proxy_not_configured"
    pay(api, db, providers, SALARY)
    for _ in range(2):
        make_due(db)
        run_worker(api, admin)
    payout = the_payout(db)
    assert (payout.status, payout.last_error_code) == ("failed", "proxy_not_configured")
    assert [a.outcome for a in attempts(db)] == ["not_sent"] * 3
    assert balance_of(db) == SALARY  # nothing left the account, nothing is stuck in transit


def test_the_user_losing_verification_stops_a_retry(
    api: TestClient, db: Session, ready: dict, mum: dict, providers: Providers
) -> None:
    admin = admin_headers(api, db)
    providers.payments.transfer_mode = "failed"
    pay(api, db, providers, SALARY)
    db.execute(update(User).values(kyc_status="reverification_required"))
    db.commit()
    make_due(db)
    run_worker(api, admin)
    payout = the_payout(db)
    assert (payout.status, payout.last_error_code) == ("failed", "user_not_eligible")
    assert len(providers.payments.transfer_calls) == 1  # no transfer for an unverified user (FR-06)
    assert balance_of(db) == SALARY


# --- Late, duplicate and out-of-order answers ---------------------------------------------------


def test_final_statuses_never_move_backwards(
    api: TestClient, db: Session, ready: dict, mum: dict, providers: Providers
) -> None:
    fake = providers.payments
    pay(api, db, providers, SALARY)
    payout = the_payout(db)
    fake.set_transfer(payout.reference, TransferStatus.SUCCESS)
    assert transfer_webhook(api, payout.reference, transfer_id=1).json()["outcome"] == "succeeded"

    # A late "pending" changes nothing.
    fake.set_transfer(payout.reference, TransferStatus.PENDING)
    assert transfer_webhook(api, payout.reference, "PENDING", transfer_id=1).json()["outcome"] == "already_final"
    # A contradicting "failed" is flagged for review, never applied: no reversal, money not doubled.
    fake.set_transfer(payout.reference, TransferStatus.FAILED)
    assert transfer_webhook(api, payout.reference, "FAILED", transfer_id=1).json()["outcome"] == "conflict_needs_review"
    payout = the_payout(db)
    assert payout.status == "success"
    assert payout.reversal_ledger_transaction_id is None
    assert payout.needs_review_reason is not None
    assert balance_of(db) == SALARY - MUM_SHARE

    admin = admin_headers(api, db)
    flagged = api.get("/v1/admin/payouts", params={"needs_review": True}, headers=admin).json()
    assert flagged["pagination"]["total"] == 1


def test_a_late_success_after_reversal_is_flagged_not_applied(
    api: TestClient, db: Session, ready: dict, mum: dict, providers: Providers
) -> None:
    admin = admin_headers(api, db)
    fake = providers.payments
    fake.transfer_mode = "failed"
    pay(api, db, providers, SALARY)
    for _ in range(2):
        make_due(db)
        run_worker(api, admin)
    payout = the_payout(db)
    assert payout.status == "failed"
    fake.set_transfer(payout.reference, TransferStatus.SUCCESS)  # an old reference "succeeds" late
    assert transfer_webhook(api, payout.reference, transfer_id=9).json()["outcome"] == "conflict_needs_review"
    payout = the_payout(db)
    assert (payout.status, payout.settlement_ledger_transaction_id) == ("failed", None)
    assert payout.needs_review_reason is not None


# --- Concurrency ------------------------------------------------------------------------------


def test_concurrent_workers_send_each_transfer_once(
    api: TestClient, db: Session, ready: dict, mum: dict, providers: Providers
) -> None:
    fake = providers.payments
    fake.transfer_mode = "not_sent"  # the split's own worker run "fails" without sending...
    pay(api, db, providers, SALARY)
    fake.transfer_mode = "pending"
    fake.transfer_calls.clear()
    make_due(db)

    errors: list[BaseException] = []
    barrier = threading.Barrier(5)

    def worker() -> None:
        session = get_sessionmaker()()
        try:
            barrier.wait()
            anyio.run(lambda: payouts.process_due(session, lambda _country: fake))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            session.close()

    threads = [threading.Thread(target=worker) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert len(fake.transfer_calls) == 1  # five workers at once, one transfer
    assert the_payout(db).attempt_count == 2


# --- Access control ---------------------------------------------------------------------------


def test_users_only_see_their_own_payouts_and_admin_endpoints_are_protected(
    api: TestClient,
    db: Session,
    outbox,
    ready: dict,
    mum: dict,
    providers: Providers,  # noqa: ANN001
) -> None:
    from tests.stage4_helpers import user

    pay(api, db, providers, SALARY)
    payout_id = the_payout(db).id
    bola = user(api, outbox, "bola@example.com")
    assert api.get(f"{PAYOUTS}/{payout_id}", headers=bola).status_code == 404
    assert api.get(PAYOUTS, headers=bola).json()["pagination"]["total"] == 0
    assert api.get(PAYOUTS).status_code == 401
    assert api.get("/v1/admin/payouts", headers=ready).status_code == 403  # a user token on an admin endpoint
    assert api.post("/v1/admin/payouts/run-due", headers=ready).status_code == 403

    admin = admin_headers(api, db)
    assert api.get(f"/v1/admin/payouts/{payout_id}", headers=admin).json()["attempts_log"][0]["action"] == "send"
    assert api.post(f"/v1/admin/payouts/{payout_id}/reconcile", headers=admin).status_code == 200
    assert api.get("/v1/admin/payouts/00000000-0000-0000-0000-000000000000", headers=admin).status_code == 404


def test_admin_reconcile_asks_the_provider_and_is_audited(
    api: TestClient, db: Session, ready: dict, mum: dict, providers: Providers
) -> None:
    admin = admin_headers(api, db)
    pay(api, db, providers, SALARY)
    payout = the_payout(db)
    providers.payments.set_transfer(payout.reference, TransferStatus.SUCCESS)
    detail = api.post(f"/v1/admin/payouts/{payout.id}/reconcile", headers=admin).json()
    assert detail["status"] == "success"
    assert detail["attempts_log"][-1]["action"] == "status_check"
    assert detail["attempts_log"][-1]["source"] == "admin"
    # A final payout is left as it is (no provider call).
    calls = len(providers.payments.verify_transfer_calls)
    assert api.post(f"/v1/admin/payouts/{payout.id}/reconcile", headers=admin).json()["status"] == "success"
    assert len(providers.payments.verify_transfer_calls) == calls
    assert db.scalar(select(AuditLog.id).where(AuditLog.action == "admin.payout_reconciled")) is not None
    db.rollback()


def test_admin_setup_check_shows_no_secrets(api: TestClient, db: Session, providers: Providers) -> None:
    admin = admin_headers(api, db)
    body = api.get("/v1/admin/payouts/setup", headers=admin).json()
    assert body["setup"]["provider"] == "flutterwave"
    assert "fixie" not in json.dumps(body).lower().replace("transfer_proxy_configured", "")
