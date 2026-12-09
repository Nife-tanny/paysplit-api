"""Notifications (stage 11): in-app + email, preferences, mandatory notices, no duplicates.

Covers the events in the Scope's list (verification result, salary received, split executed full
or partial, insufficient funds, transfer retrying / failed, receipt per transfer, new sign-in),
the email outbox (retries, giving up, two workers at once), preferences (only optional emails;
mandatory ones still go; money unaffected), privacy (no full account numbers) and access (user A
can't read or mark user B's notifications).
"""

import threading
import time
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.db.base import utcnow
from app.db.session import get_sessionmaker
from app.models import AuditLog, KycVerification, Notification, SalaryAccount, SplitExecution, User
from app.providers.email import EmailMessage, EmailSender, EmailSendError, InMemoryEmailSender
from app.providers.types import TransferStatus
from app.services import notifications
from tests import test_splits
from tests.helpers import PASSWORD, signed_in_user
from tests.kyc_helpers import complete_profile, didit_event, send_didit
from tests.salary_helpers import admin_headers
from tests.stage4_helpers import FLW_HASH, Providers, add_beneficiary, add_wallet
from tests.test_payouts import make_due, run_worker, the_payout, transfer_webhook
from tests.test_splits import NAIRA, active_rule, balance_of, fixed, flw_webhook, pay

ada = test_splits.ada
ready = test_splits.ready

SALARY = 200_000 * NAIRA
PREFS = "/v1/me/notification-preferences"
BENEFICIARY_ACCOUNT = "0690000031"  # the full number must never appear in a notification or email


@pytest.fixture(autouse=True)
def flw_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FLUTTERWAVE_SECRET_HASH", FLW_HASH)


def rows(db: Session, kind: str | None = None) -> list[Notification]:
    query = select(Notification).order_by(Notification.created_at, Notification.kind)
    if kind:
        query = query.where(Notification.kind == kind)
    result = list(db.scalars(query).all())
    db.rollback()
    return result


def templates(outbox: InMemoryEmailSender) -> list[str]:
    return [m.template for m in outbox.outbox if m.template.startswith("notification_")]


@pytest.fixture
def mum_and_car(api: TestClient, ready: dict) -> dict:
    """Mum gets 25% (a transfer); Car wants a fixed ₦180,000 that won't fit after Mum (skipped)."""
    mum = add_beneficiary(api, ready)
    active_rule(api, ready, mum, destination_type="beneficiary", percentage_bps=2500, priority=1)
    car = add_wallet(api, ready, "Car")
    active_rule(api, ready, car, **fixed(180_000 * NAIRA), priority=2)
    return {"mum": mum, "car": car}


# --- The money events, end to end -----------------------------------------------------------------


def test_salary_split_and_receipt_are_notified_and_emailed_once(
    api: TestClient, db: Session, ready: dict, mum_and_car: dict, providers: Providers, outbox: InMemoryEmailSender
) -> None:
    pay(api, db, providers, SALARY)

    kinds = [n.kind for n in rows(db)]
    assert sorted(kinds) == ["insufficient_funds", "salary_received", "split_executed"]
    (salary,) = rows(db, "salary_received")
    assert salary.title == "Salary received: ₦200,000.00"
    assert (salary.category, salary.mandatory) == ("salary", False)
    (split,) = rows(db, "split_executed")
    assert split.data["status"] == "pending"  # Mum's transfer is on its way
    assert "Mum: ₦50,000.00 being sent" in split.body
    assert "Car: skipped (not enough money left; needed ₦180,000.00, ₦150,000.00 was left)" in split.body
    (short,) = rows(db, "insufficient_funds")
    assert short.data["skipped"][0]["requested_kobo"] == 180_000 * NAIRA

    # The emails went out right after the webhook was answered (background), one per notification.
    assert sorted(templates(outbox)) == [
        "notification_insufficient_funds",
        "notification_salary_received",
        "notification_split_executed",
    ]
    assert all(n.email_status == "sent" and n.email_sent_at is not None for n in rows(db))

    # Flutterwave confirms the transfer: a receipt (FR-24 "receipt for each successful disbursement").
    payout = the_payout(db)
    providers.payments.set_transfer(payout.reference, TransferStatus.SUCCESS)
    assert transfer_webhook(api, payout.reference).json()["outcome"] == "succeeded"
    (receipt,) = rows(db, "transfer_receipt")
    assert receipt.title == "Receipt: ₦50,000.00 sent to Mum"
    assert "account ending 0031" in receipt.body
    assert receipt.data["receipt_url"].endswith("/receipt.pdf")
    assert api.get(receipt.data["receipt_url"], headers=ready).status_code == 200  # the link works

    # Duplicate webhooks: no new notification, no new email.
    sent_before = len(outbox.outbox)
    assert transfer_webhook(api, payout.reference).json()["outcome"] == "duplicate"
    assert len(rows(db)) == 4
    assert len(outbox.outbox) == sent_before

    # Privacy: never the full account number, in the app or in the email (FR-24).
    for n in rows(db):
        assert BENEFICIARY_ACCOUNT not in n.body + str(n.data)
    for message in outbox.outbox:
        assert BENEFICIARY_ACCOUNT not in message.text + message.html


def test_duplicate_salary_webhook_does_not_notify_twice(
    api: TestClient, db: Session, ready: dict, providers: Providers, outbox: InMemoryEmailSender
) -> None:
    wallet = add_wallet(api, ready, "Savings")
    active_rule(api, ready, wallet, percentage_bps=1000)
    reference = db.scalar(select(SalaryAccount.reference))
    db.rollback()
    transaction_id = providers.payments.add_payin(reference, SALARY)
    barrier = threading.Barrier(4)

    def deliver() -> None:
        barrier.wait()
        flw_webhook(api, transaction_id, reference)

    # Flutterwave sends the same notification 4 times at once, then once more late.
    threads = [threading.Thread(target=deliver) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert flw_webhook(api, transaction_id, reference).json()["outcome"] == "duplicate"
    assert len(rows(db, "salary_received")) == 1
    assert len(rows(db, "split_executed")) == 1
    assert templates(outbox).count("notification_salary_received") == 1


def test_failed_transfer_is_always_emailed_but_optional_emails_respect_preferences(
    api: TestClient, db: Session, ready: dict, providers: Providers, outbox: InMemoryEmailSender
) -> None:
    mum = add_beneficiary(api, ready)
    active_rule(api, ready, mum, destination_type="beneficiary", percentage_bps=2500, priority=1)
    off = {"salary": False, "splits": False, "transfers": False, "receipts": False}
    assert api.patch(PREFS, headers=ready, json={"email": off}).status_code == 200

    admin = admin_headers(api, db)
    providers.payments.transfer_mode = "failed"
    pay(api, db, providers, SALARY)
    make_due(db)
    run_worker(api, admin)
    make_due(db)
    assert run_worker(api, admin)["outcomes"] == {"failed": 1}

    # Every event is still in the app (preferences only change emails)...
    kinds = {n.kind: n for n in rows(db)}
    assert set(kinds) == {"salary_received", "split_executed", "transfer_retrying", "transfer_failed"}
    # ...the optional ones were not emailed...
    for kind in ("salary_received", "split_executed", "transfer_retrying"):
        assert (kinds[kind].email_status, kinds[kind].email_error) == ("skipped", "turned_off_by_user")
    # ...and the failed transfer was: money that didn't arrive is a service notice (mandatory).
    failed = kinds["transfer_failed"]
    assert failed.mandatory and failed.email_status == "pending"  # queued; the next tick sends it
    # The failure happened inside the admin's worker run, which doesn't send emails: the next
    # scheduler tick (or the next webhook) does. Run the delivery like the tick would.
    session = get_sessionmaker()()
    try:
        assert notifications.deliver_pending(session, outbox) == {"sent": 1}
    finally:
        session.close()
    assert templates(outbox) == ["notification_transfer_failed"]
    assert "back in your salary account" in outbox.outbox[-1].text
    assert "always sent" in outbox.outbox[-1].text

    # A retried transfer is notified once, not once per retry (no spam).
    assert len(rows(db, "transfer_retrying")) == 1
    # Preferences never change the money: the failed transfer was reversed exactly as without them.
    assert balance_of(db) == SALARY


def test_a_notification_problem_never_blocks_the_money(
    api: TestClient, db: Session, ready: dict, providers: Providers, monkeypatch: pytest.MonkeyPatch
) -> None:
    wallet = add_wallet(api, ready, "Savings")
    active_rule(api, ready, wallet, percentage_bps=5000)

    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("notification store is down")

    monkeypatch.setattr(notifications, "notify", broken)
    pay(api, db, providers, SALARY)
    assert db.scalars(select(SplitExecution)).one().status == "successful"
    db.rollback()
    assert balance_of(db, wallet_id=wallet["id"]) == SALARY // 2
    assert rows(db) == []


# --- Security notices -----------------------------------------------------------------------------


def test_new_device_sign_in_sends_a_mandatory_alert(api: TestClient, db: Session, outbox: InMemoryEmailSender) -> None:
    headers = signed_in_user(api, outbox)  # the first sign-in after sign-up: nothing to compare with
    assert rows(db, "new_login") == []
    again = api.post("/v1/auth/login", json={"email": "ada@example.com", "password": PASSWORD})
    assert again.status_code == 200
    assert rows(db, "new_login") == []  # same browser, same network: a known device

    # Everything optional off: the security alert still goes.
    off = {k: False for k in ("salary", "splits", "transfers", "receipts", "reminders", "summaries")}
    assert api.patch(PREFS, headers=headers, json={"email": off}).status_code == 200
    phone = api.post(
        "/v1/auth/login",
        json={"email": "ada@example.com", "password": PASSWORD},
        headers={"User-Agent": "PaySplitPhone/1.0 (Android 14)"},
    )
    assert phone.status_code == 200
    (alert,) = rows(db, "new_login")
    assert (alert.category, alert.mandatory, alert.email_status) == ("security", True, "sent")
    assert "PaySplitPhone/1.0 (Android 14)" in alert.body
    assert "change your password" in alert.body
    email = outbox.outbox[-1]
    assert email.template == "notification_new_login" and email.to_email == "ada@example.com"
    assert PASSWORD not in email.text

    # A wrong password from a new device is not a sign-in: no alert.
    api.post(
        "/v1/auth/login",
        json={"email": "ada@example.com", "password": "wrong-password-1"},
        headers={"User-Agent": "Thief/1.0"},
    )
    assert len(rows(db, "new_login")) == 1


@pytest.mark.usefixtures("didit_webhooks")
def test_verification_result_is_notified_once(
    api: TestClient,
    db: Session,
    outbox: InMemoryEmailSender,
    fake_kyc,  # noqa: ANN001
) -> None:
    headers = signed_in_user(api, outbox)
    complete_profile(api, headers)
    assert api.post("/v1/kyc/sessions", headers=headers).status_code == 200
    user_id = str(db.scalar(select(User.id)))
    session_id = db.scalar(select(KycVerification.provider_session_id))
    db.rollback()
    approved = didit_event(session_id, "Approved", vendor_data=user_id, created_at=int(time.time()))
    assert send_didit(api, approved).json()["outcome"] == "applied"
    assert send_didit(api, approved).json()["outcome"] == "duplicate"

    (result,) = rows(db, "verification_result")
    assert result.title == "You're verified"
    assert (result.category, result.mandatory, result.data["kyc_status"]) == ("verification", True, "approved")
    assert templates(outbox) == ["notification_verification_result"]
    assert "BVN" not in result.body and "NIN" not in result.body  # no identity data


# --- Preferences API -----------------------------------------------------------------------------


def test_preferences_default_on_and_only_optional_ones_can_change(
    api: TestClient, db: Session, outbox: InMemoryEmailSender
) -> None:
    headers = signed_in_user(api, outbox)
    assert api.get(PREFS).status_code == 401

    body = api.get(PREFS, headers=headers).json()
    assert all(body["email"].values()) and body["updated_at"] is None
    assert {a["category"] for a in body["always_sent"]} == {"security", "verification", "transfers"}
    assert "transfer_failed" in next(a for a in body["always_sent"] if a["category"] == "transfers")["kinds"]

    changed = api.patch(PREFS, headers=headers, json={"email": {"receipts": False, "summaries": False}})
    assert changed.status_code == 200
    assert changed.json()["email"]["receipts"] is False and changed.json()["email"]["salary"] is True
    assert api.get(PREFS, headers=headers).json()["email"]["summaries"] is False
    entry = db.scalars(select(AuditLog).where(AuditLog.action == "user.notification_preferences_updated")).one()
    assert entry.details == {"email": {"receipts": False, "summaries": False}}
    db.rollback()

    mandatory = api.patch(PREFS, headers=headers, json={"email": {"security": False}})
    assert (mandatory.status_code, mandatory.json()["error"]["code"]) == (422, "notification_mandatory")
    unknown = api.patch(PREFS, headers=headers, json={"email": {"marketing": False}})
    assert (unknown.status_code, unknown.json()["error"]["code"]) == (422, "unknown_notification_category")
    assert api.patch(PREFS, headers=headers, json={"email": {}}).status_code == 422
    assert api.patch(PREFS, headers=headers, json={"push": {"salary": True}}).status_code == 422


def test_users_cannot_see_or_mark_each_others_notifications(
    api: TestClient, db: Session, outbox: InMemoryEmailSender
) -> None:
    ada_headers = signed_in_user(api, outbox)
    bola_headers = signed_in_user(api, outbox, email="bola@example.com")
    ada_id = db.scalar(select(User.id).where(User.email == "ada@example.com"))
    note = notifications.notify(
        db, user_id=ada_id, kind="salary_received", title="Salary received", body="x", dedupe_key="salary:test"
    )
    db.commit()
    assert api.get("/v1/notifications", headers=bola_headers).json()["pagination"]["total"] == 0
    assert api.post(f"/v1/notifications/{note}/read", headers=bola_headers).status_code == 404
    mine = api.get("/v1/notifications?category=salary", headers=ada_headers).json()
    assert mine["data"][0]["email"]["status"] == "pending" and mine["data"][0]["category"] == "salary"


# --- The email outbox --------------------------------------------------------------------------


class FlakySender(EmailSender):
    name = "flaky"

    def __init__(self, failures: int) -> None:
        self.failures, self.sent = failures, []

    def send(self, message: EmailMessage) -> str:
        if self.failures > 0:
            self.failures -= 1
            raise EmailSendError("provider unavailable")
        self.sent.append(message)
        return f"msg-{len(self.sent)}"


def _queued(db: Session, email: str = "ada@example.com", key: str = "salary:1") -> None:
    user_id = db.scalar(select(User.id).where(User.email == email))
    notifications.notify(db, user_id=user_id, kind="salary_received", title="Salary", body="x", dedupe_key=key)
    db.commit()


def test_failed_sends_are_retried_later_then_given_up(api: TestClient, db: Session, outbox) -> None:  # noqa: ANN001
    signed_in_user(api, outbox)
    _queued(db)
    sender, now = FlakySender(failures=99), utcnow()

    assert notifications.deliver_pending(db, sender, now=now) == {"retry_scheduled": 1}
    row = rows(db)[0]
    assert (row.email_status, row.email_attempts, row.email_error) == ("pending", 1, "provider_error")
    assert row.email_next_attempt_at > now  # waits before the next try
    assert notifications.deliver_pending(db, sender, now=now) == {}  # not due yet

    for _ in range(3):
        now += timedelta(hours=2)
        notifications.deliver_pending(db, sender, now=now)
    now += timedelta(hours=2)
    assert notifications.deliver_pending(db, sender, now=now) == {"failed": 1}
    row = rows(db)[0]
    assert (row.email_status, row.email_attempts, row.email_next_attempt_at) == ("failed", 5, None)
    assert notifications.deliver_pending(db, FlakySender(0), now=now + timedelta(days=1)) == {}  # given up


def test_a_send_that_recovers_is_sent_once(api: TestClient, db: Session, outbox) -> None:  # noqa: ANN001
    signed_in_user(api, outbox)
    _queued(db)
    sender, now = FlakySender(failures=1), utcnow()
    notifications.deliver_pending(db, sender, now=now)
    assert notifications.deliver_pending(db, sender, now=now + timedelta(minutes=2)) == {"sent": 1}
    assert notifications.deliver_pending(db, sender, now=now + timedelta(hours=1)) == {}
    assert len(sender.sent) == 1
    assert rows(db)[0].email_message_id == "msg-1"


class SlowSender(EmailSender):
    name = "slow"

    def __init__(self) -> None:
        self.sent: list[str] = []
        self._lock = threading.Lock()

    def send(self, message: EmailMessage) -> str:
        time.sleep(0.2)  # long enough for the other worker to look at the same rows
        with self._lock:
            self.sent.append(message.subject)
        return "ok"


def test_two_workers_at_once_never_send_an_email_twice(api: TestClient, db: Session, outbox) -> None:  # noqa: ANN001
    signed_in_user(api, outbox)
    for i in range(6):
        _queued(db, key=f"salary:{i}")
    sender = SlowSender()

    def worker() -> None:
        session = get_sessionmaker()()
        try:
            notifications.deliver_pending(session, sender)
        finally:
            session.close()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(sender.sent) == 6  # every email once, none twice
    assert {n.email_status for n in rows(db)} == {"sent"}


def test_a_crashed_worker_is_taken_over_after_its_lease(api: TestClient, db: Session, outbox) -> None:  # noqa: ANN001
    signed_in_user(api, outbox)
    _queued(db)
    now = utcnow()
    notifications.claim_emails(db, now=now)  # claimed, then the worker "crashes" before sending
    assert notifications.deliver_pending(db, outbox, now=now + timedelta(minutes=5)) == {}  # still leased
    assert notifications.deliver_pending(db, outbox, now=now + timedelta(minutes=11)) == {"sent": 1}


def test_disabled_accounts_are_not_emailed(api: TestClient, db: Session, outbox) -> None:  # noqa: ANN001
    signed_in_user(api, outbox)
    _queued(db)
    db.execute(update(User).values(is_active=False))
    db.commit()
    before = len(outbox.outbox)
    assert notifications.deliver_pending(db, outbox) == {"skipped": 1}
    assert len(outbox.outbox) == before
    assert rows(db)[0].email_error == "account_disabled"


def test_the_scheduler_tick_sends_queued_emails(
    api: TestClient, db: Session, outbox: InMemoryEmailSender, providers: Providers
) -> None:
    signed_in_user(api, outbox)
    _queued(db)
    session = get_sessionmaker()()
    try:
        import anyio

        from app.models.scheduler import RunTrigger
        from app.services import scheduler

        reports = anyio.run(
            lambda: scheduler.tick(
                session,
                lambda _country: providers.payments,
                trigger=RunTrigger.ADMIN,
                now=utcnow(),
                only=["notification_emails"],
                email_sender=outbox,
            )
        )
    finally:
        session.close()
    assert reports[0].outcome == "succeeded" and reports[0].result == {"sent": 1}
    assert templates(outbox) == ["notification_salary_received"]
    assert "notification preferences" in outbox.outbox[-1].text  # optional: says how to turn it off
