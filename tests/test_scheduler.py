"""Scheduler (stage 8): missed runs, reconciliation, reminders, monthly summary, no duplicate runs.

Jobs are called with an explicit `now`, so each test can stand at "8 AM Lagos on the 1st" without
waiting for it. The tick endpoint and admin endpoints are tested through the API.
"""

import threading
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import anyio
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.base import utcnow
from app.db.session import get_sessionmaker
from app.models import AuditLog, Notification, Payout, SalaryPayment, SchedulerRun, SplitExecution, User
from app.models.scheduler import RunTrigger
from app.services import ledger, scheduler, splits, summaries
from app.services.salary_date import today_in_lagos
from tests import test_splits
from tests.helpers import signed_in_user
from tests.salary_helpers import admin_headers
from tests.stage4_helpers import Providers, add_beneficiary, add_wallet
from tests.test_payouts import make_due
from tests.test_splits import NAIRA, active_rule, balance_of, fixed, pay

ada = test_splits.ada
ready = test_splits.ready

LAGOS = ZoneInfo("Africa/Lagos")
TOKEN = "test-scheduler-token-0123456789abcdef"
TICK = "/v1/internal/scheduler/tick"
SALARY = 200_000 * NAIRA


def at(year: int, month: int, day: int, hour: int = 10) -> datetime:
    return datetime(year, month, day, hour, tzinfo=LAGOS)


def run_tick(
    providers: Providers, now: datetime, *, trigger: RunTrigger = RunTrigger.CRON, only: list[str] | None = None
) -> dict[str, scheduler.JobReport]:
    """One scheduler tick with its own database session, like a real request."""
    session = get_sessionmaker()()
    try:
        reports = anyio.run(
            lambda: scheduler.tick(session, lambda _country: providers.payments, trigger=trigger, now=now, only=only)
        )
    finally:
        session.close()
    return {r.job: r for r in reports}


@pytest.fixture
def token(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(get_settings(), "scheduler_token", __import__("pydantic").SecretStr(TOKEN))
    return TOKEN


def count(db: Session, model: type, *where: object) -> int:
    value = db.scalar(select(func.count()).select_from(model).where(*where)) or 0
    db.rollback()
    return int(value)


def notes(db: Session, kind: str) -> list[Notification]:
    rows = list(db.scalars(select(Notification).where(Notification.kind == kind)).all())
    db.rollback()
    return rows


# --- The tick endpoint: a machine-to-machine secret, never open ---------------------------


def test_tick_is_closed_until_a_token_is_configured(api: TestClient, providers: Providers) -> None:
    response = api.post(TICK, headers={"X-Scheduler-Token": "anything"})
    assert (response.status_code, response.json()["error"]["code"]) == (503, "scheduler_not_configured")


def test_tick_rejects_a_missing_or_wrong_token(api: TestClient, providers: Providers, token: str) -> None:
    assert api.post(TICK).status_code == 401
    assert api.post(TICK, headers={"X-Scheduler-Token": token + "x"}).status_code == 401
    # A user's or admin's login token is not the scheduler token either.
    assert api.post(TICK, headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_tick_with_the_token_runs_the_jobs(api: TestClient, db: Session, providers: Providers, token: str) -> None:
    response = api.post(TICK, headers={"X-Scheduler-Token": token})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["trigger"] == "cron"
    assert [j["job"] for j in body["jobs"]] == list(scheduler.JOB_NAMES)
    assert {j["outcome"] for j in body["jobs"]} <= {"succeeded", "not_due"}
    # A second tick in the same 5-minute window doesn't run the money jobs again.
    again = {j["job"]: j["outcome"] for j in api.post(TICK, headers={"X-Scheduler-Token": token}).json()["jobs"]}
    assert again["missed_splits"] == again["payout_reconciliation"] == "skipped_already_done"


# --- Missed runs ------------------------------------------------------------------------


def test_a_confirmed_salary_without_a_split_is_split_by_the_scheduler_once(
    api: TestClient, db: Session, ready: dict, providers: Providers, monkeypatch: pytest.MonkeyPatch
) -> None:
    rent = add_wallet(api, ready, "Rent")
    active_rule(api, ready, rent, **fixed(50_000 * NAIRA), priority=1)
    # The split that normally runs right after the credit crashes (e.g. a deploy at the wrong moment).
    monkeypatch.setattr(splits, "run_automatic_safely", lambda _db, _payment_id: None)
    pay(api, db, providers, SALARY)
    monkeypatch.undo()
    assert count(db, SplitExecution) == 0
    assert balance_of(db) == SALARY  # the credit is safe; only the split is missing

    # Within the 2-minute grace period the payment is left to its own split.
    assert run_tick(providers, utcnow())["missed_splits"].result["found"] == 0
    later = utcnow() + timedelta(minutes=6)  # past the grace period, in a new 5-minute window
    report = run_tick(providers, later)["missed_splits"]
    assert (report.outcome, report.result) == ("succeeded", {"found": 1, "by_status": {"successful": 1}})
    assert balance_of(db, wallet_id=rent["id"]) == 50_000 * NAIRA

    # Next tick (and a webhook copy arriving late) can't split it again: UNIQUE salary_payment_id.
    assert run_tick(providers, later + timedelta(minutes=10))["missed_splits"].result["found"] == 0
    assert count(db, SplitExecution) == 1
    assert balance_of(db) == SALARY - 50_000 * NAIRA


def test_daily_jobs_wait_for_8am_lagos_but_money_jobs_always_run(providers: Providers, db: Session) -> None:
    early = run_tick(providers, at(2027, 3, 10, hour=6))
    assert early["ledger_integrity"].outcome == "not_due"
    assert early["upcoming_split_reminders"].outcome == "not_due"
    assert early["monthly_summary"].outcome == "not_due"
    assert early["missed_splits"].outcome == "succeeded"
    assert early["payout_reconciliation"].outcome == "succeeded"

    morning = run_tick(providers, at(2027, 3, 10, hour=8))
    assert morning["ledger_integrity"].period_key == "2027-03-10"
    assert morning["monthly_summary"].period_key == "2027-02"
    assert all(r.outcome == "succeeded" for r in morning.values())


def test_each_daily_and_monthly_job_runs_once_per_period(providers: Providers, db: Session) -> None:
    run_tick(providers, at(2027, 3, 10, hour=9))
    again = run_tick(providers, at(2027, 3, 10, hour=15))
    assert again["ledger_integrity"].outcome == "skipped_already_done"
    assert again["upcoming_split_reminders"].outcome == "skipped_already_done"
    assert again["monthly_summary"].outcome == "skipped_already_done"
    next_day = run_tick(providers, at(2027, 3, 11, hour=9))
    assert next_day["ledger_integrity"].outcome == "succeeded"  # a new Lagos date = a new period
    assert next_day["monthly_summary"].outcome == "skipped_already_done"  # still February's summary
    assert count(db, SchedulerRun, SchedulerRun.job == "monthly_summary") == 1


def test_a_missed_first_of_the_month_is_caught_up_later(providers: Providers, db: Session) -> None:
    # The server slept through 1 and 2 March: the first tick on 3 March still sends February's summary.
    report = run_tick(providers, at(2027, 3, 3, hour=11))["monthly_summary"]
    assert (report.outcome, report.period_key) == ("succeeded", "2027-02")


def test_concurrent_ticks_run_each_job_once(providers: Providers, db: Session) -> None:
    now = at(2027, 3, 10, hour=9)
    results: list[dict[str, scheduler.JobReport]] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            results.append(run_tick(providers, now))
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assert below
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    for job in scheduler.JOB_NAMES:
        outcomes = [r[job].outcome for r in results]
        assert outcomes.count("succeeded") == 1, (job, outcomes)
        assert set(outcomes) <= {"succeeded", "skipped_running", "skipped_already_done"}
    assert count(db, SchedulerRun) == len(scheduler.JOB_NAMES)


def test_a_crashed_run_is_taken_over_after_its_lease_and_a_live_one_is_left_alone(
    providers: Providers, db: Session
) -> None:
    now = at(2027, 3, 10, hour=9)
    run, _ = scheduler.claim(db, "ledger_integrity", "2027-03-10", RunTrigger.CRON, now)
    assert run is not None
    # Someone else is running it right now (lease still valid): skip.
    assert run_tick(providers, now, only=["ledger_integrity"])["ledger_integrity"].outcome == "skipped_running"
    # That runner crashed: once the 10-minute lease is over, the next tick takes it over.
    later = now + timedelta(minutes=11)
    report = run_tick(providers, later, only=["ledger_integrity"])["ledger_integrity"]
    assert report.outcome == "succeeded"
    row = db.scalars(select(SchedulerRun).where(SchedulerRun.job == "ledger_integrity")).one()
    db.rollback()
    assert (row.status, row.attempts) == ("succeeded", 2)


def test_a_failing_job_is_recorded_retried_and_never_stops_the_others(
    providers: Providers, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(_db: Session, _ctx: scheduler.JobContext) -> dict:
        raise RuntimeError("boom with secret details")

    specs = tuple(
        scheduler.JobSpec(s.name, s.cadence, broken, s.description) if s.name == "ledger_integrity" else s
        for s in scheduler.JOBS
    )
    monkeypatch.setattr(scheduler, "JOBS", specs)
    now = at(2027, 3, 10, hour=9)
    first = run_tick(providers, now)
    assert first["ledger_integrity"].outcome == "failed"
    assert first["upcoming_split_reminders"].outcome == "succeeded"  # later jobs still ran
    row = db.scalars(select(SchedulerRun).where(SchedulerRun.job == "ledger_integrity")).one()
    db.rollback()
    assert (row.status, row.error) == ("failed", "RuntimeError")  # the class name only, never the message

    for minutes in range(1, scheduler.MAX_PERIODIC_ATTEMPTS):
        assert run_tick(providers, now + timedelta(minutes=10 * minutes))["ledger_integrity"].outcome == "failed"
    gave_up = run_tick(providers, now + timedelta(hours=2))["ledger_integrity"]
    assert gave_up.outcome == "skipped_gave_up"  # stops hammering after 5 failures

    monkeypatch.undo()  # fixed: an admin run retries it
    retried = run_tick(providers, now + timedelta(hours=3), trigger=RunTrigger.ADMIN, only=["ledger_integrity"])
    assert retried["ledger_integrity"].outcome == "succeeded"


# --- Reconciliation ---------------------------------------------------------------------


def test_payout_retries_fall_due_and_the_scheduler_sends_them(
    api: TestClient, db: Session, ready: dict, providers: Providers
) -> None:
    mum = add_beneficiary(api, ready)
    active_rule(api, ready, mum, destination_type="beneficiary", percentage_bps=2500, priority=1)
    providers.payments.transfer_mode = "failed"
    pay(api, db, providers, SALARY)
    payout = db.scalars(select(Payout)).one()
    db.rollback()
    assert (payout.status, payout.attempt_count) == ("retrying", 1)

    providers.payments.transfer_mode = "success"
    make_due(db)
    report = run_tick(providers, utcnow())["payout_reconciliation"]
    assert report.outcome == "succeeded" and report.result["claimed"] == 1
    payout = db.scalars(select(Payout)).one()
    db.rollback()
    assert payout.attempt_count == 2
    assert [c.reference for c in providers.payments.transfer_calls] == [payout.reference, f"{payout.reference}_r2"]


def test_pending_admin_payins_are_reconciled_with_the_provider(
    api: TestClient, db: Session, ready: dict, providers: Providers
) -> None:
    admin = admin_headers(api, db)
    user_id = str(db.scalar(select(User.id).where(User.email == "ada@example.com")))
    db.rollback()
    started = api.post(
        "/v1/admin/salary-payins",
        json={"user_id": user_id, "amount_kobo": SALARY},
        headers={**admin, "Idempotency-Key": "payin-sched-0001"},
    )
    assert started.status_code == 202 and started.json()["status"] == "pending"
    # The webhook never arrives. A tick a minute later asks Flutterwave and credits it exactly once.
    report = run_tick(providers, utcnow() + timedelta(minutes=2))["payin_reconciliation"]
    assert report.result == {"checked": 1, "outcomes": {"credited": 1}}
    payment = db.get(SalaryPayment, started.json()["id"])
    db.rollback()
    assert (payment.status, payment.confirmed_by) == ("confirmed", "reconcile")
    assert balance_of(db) == SALARY
    assert run_tick(providers, utcnow() + timedelta(minutes=10))["payin_reconciliation"].result["checked"] == 0
    assert count(db, AuditLog, AuditLog.action == "system.salary_payin_reconciled") == 1


def test_a_payin_the_provider_never_saw_is_failed_after_30_minutes(
    api: TestClient, db: Session, ready: dict, providers: Providers
) -> None:
    admin = admin_headers(api, db)
    user_id = str(db.scalar(select(User.id).where(User.email == "ada@example.com")))
    db.rollback()
    started = api.post(
        "/v1/admin/salary-payins",
        json={"user_id": user_id, "amount_kobo": SALARY},
        headers={**admin, "Idempotency-Key": "payin-sched-0002"},
    ).json()
    providers.payments.payins.clear()  # Flutterwave has no record of it
    assert run_tick(providers, utcnow() + timedelta(minutes=2))["payin_reconciliation"].result["outcomes"] == {
        "not_found_yet": 1
    }
    db.execute(
        update(SalaryPayment)
        .where(SalaryPayment.id == started["id"])
        .values(created_at=utcnow() - timedelta(minutes=40))
    )
    db.commit()
    outcomes = run_tick(providers, utcnow() + timedelta(minutes=10))["payin_reconciliation"].result["outcomes"]
    assert outcomes == {"failed_not_found": 1}
    assert balance_of(db) == 0  # nothing credited


def test_an_unreachable_provider_is_counted_and_retried_next_tick(
    api: TestClient, db: Session, ready: dict, providers: Providers
) -> None:
    admin = admin_headers(api, db)
    user_id = str(db.scalar(select(User.id).where(User.email == "ada@example.com")))
    db.rollback()
    api.post(
        "/v1/admin/salary-payins",
        json={"user_id": user_id, "amount_kobo": SALARY},
        headers={**admin, "Idempotency-Key": "payin-sched-0003"},
    )
    providers.payments.verify_fail = True
    report = run_tick(providers, utcnow() + timedelta(minutes=2))["payin_reconciliation"]
    assert report.result["outcomes"] == {"provider_unreachable": 1}
    providers.payments.verify_fail = False
    report = run_tick(providers, utcnow() + timedelta(minutes=10))["payin_reconciliation"]
    assert report.result["outcomes"] == {"credited": 1}


def test_ledger_integrity_check_reports_counts_only(
    api: TestClient, db: Session, ready: dict, providers: Providers
) -> None:
    pay(api, db, providers, SALARY)
    report = run_tick(providers, at(2027, 3, 10, hour=9), only=["ledger_integrity"])["ledger_integrity"]
    assert report.result["ok"] is True
    assert report.result["liabilities_kobo"] == SALARY
    assert report.result["payouts_needing_review"] == 0


# --- Upcoming-split reminders -------------------------------------------------------------


def set_day(api: TestClient, headers: dict, day: int) -> None:
    assert api.put("/v1/me/salary-date", json={"day_of_month": day}, headers=headers).status_code == 200


@pytest.fixture
def planned(api: TestClient, ready: dict) -> dict:
    """Ada: verified, salary account, two active rules, salary expected on the 12th."""
    rent = add_wallet(api, ready, "Rent")
    mum = add_beneficiary(api, ready)
    active_rule(api, ready, rent, **fixed(100_000 * NAIRA), priority=1)
    active_rule(api, ready, mum, destination_type="beneficiary", percentage_bps=2500, priority=2)
    set_day(api, ready, 12)
    return ready


def test_a_reminder_is_sent_once_when_salary_is_two_days_away(
    api: TestClient, db: Session, planned: dict, providers: Providers
) -> None:
    assert run_tick(providers, at(2027, 3, 9))["upcoming_split_reminders"].result.get("sent") is None  # 3 days away
    report = run_tick(providers, at(2027, 3, 10))["upcoming_split_reminders"]
    assert report.result["sent"] == 1
    # The next two days are new periods, but the reminder for 12 March was already sent.
    assert run_tick(providers, at(2027, 3, 11))["upcoming_split_reminders"].result["already_sent"] == 1
    run_tick(providers, at(2027, 3, 12))

    [note] = notes(db, "upcoming_split")
    assert note.dedupe_key == "upcoming_split:2027-03-12"
    assert note.data["expected_is_estimate"] is True
    assert "estimate, not a confirmed payment" in note.body
    assert "1. To Rent: ₦100,000.00" in note.body and "2. To Mum: 25%" in note.body
    assert "0690000031" not in note.body  # no account numbers in notifications (FR-24)

    listed = api.get("/v1/notifications", headers=planned).json()
    assert (listed["unread_count"], listed["data"][0]["kind"]) == (1, "upcoming_split")


def test_no_reminder_without_active_rules_or_when_salary_already_arrived(
    api: TestClient, db: Session, planned: dict, providers: Providers
) -> None:
    pay(api, db, providers, 50_000 * NAIRA)
    # The salary arrived early (8 March) for the 12 March cycle.
    db.execute(update(SalaryPayment).values(confirmed_at=at(2027, 3, 8)))
    db.commit()
    assert run_tick(providers, at(2027, 3, 10))["upcoming_split_reminders"].result == {
        "date": "2027-03-10",
        "salary_already_received": 1,
    }
    assert notes(db, "upcoming_split") == []


def test_unverified_users_and_users_without_rules_get_no_reminder(
    api: TestClient,
    db: Session,
    outbox,
    providers: Providers,
    fake_kyc,  # noqa: ANN001
) -> None:
    bola = signed_in_user(api, outbox, "bola@example.com")
    set_day(api, bola, 12)
    assert scheduler.reminder_candidates(db) == []
    db.rollback()
    assert run_tick(providers, at(2027, 3, 10))["upcoming_split_reminders"].result == {"date": "2027-03-10"}


def test_day_31_reminds_before_the_last_day_of_a_short_month(
    api: TestClient, db: Session, planned: dict, providers: Providers
) -> None:
    set_day(api, planned, 31)
    report = run_tick(providers, at(2027, 2, 26))["upcoming_split_reminders"]  # Feb 2027 ends on the 28th
    assert report.result["sent"] == 1
    assert notes(db, "upcoming_split")[0].dedupe_key == "upcoming_split:2027-02-28"


# --- Monthly summary ------------------------------------------------------------------------


def this_month_and_next_first() -> tuple[str, datetime]:
    today = today_in_lagos()
    month = summaries.month_key(today)
    first = date(today.year + (today.month == 12), today.month % 12 + 1, 1)
    return month, datetime(first.year, first.month, 1, 9, tzinfo=LAGOS)


def test_monthly_summary_reconciles_with_the_ledger_and_is_sent_once(
    api: TestClient,
    db: Session,
    ready: dict,
    providers: Providers,
    outbox,  # noqa: ANN001
) -> None:
    rent = add_wallet(api, ready, "Rent")
    mum = add_beneficiary(api, ready)
    active_rule(api, ready, rent, **fixed(100_000 * NAIRA), priority=1)
    active_rule(api, ready, mum, destination_type="beneficiary", percentage_bps=2500, priority=2)
    car = add_wallet(api, ready, "Car")
    active_rule(api, ready, car, **fixed(500_000 * NAIRA), priority=3)  # can't be funded: skipped
    providers.payments.transfer_mode = "failed"
    pay(api, db, providers, SALARY)  # Mum's transfer fails 3 times and is returned
    for _ in range(2):
        make_due(db)
        anyio.run(lambda: run_tick_payouts(providers))
    signed_in_user(api, outbox, "quiet@example.com")  # no money movements: no summary

    month, first_of_next = this_month_and_next_first()
    report = run_tick(providers, first_of_next, only=["monthly_summary"])["monthly_summary"]
    assert report.result == {"month": month, "users": 1, "sent": 1}

    [note] = notes(db, "monthly_summary")
    data = note.data
    assert data["reconciles"] is True and data["complete"] is True
    assert data["salary_received_kobo"] == SALARY
    assert data["allocated_to_wallets_kobo"] == 100_000 * NAIRA
    assert data["set_aside_for_beneficiaries_kobo"] == 50_000 * NAIRA
    assert data["returned_from_failed_transfers_kobo"] == 50_000 * NAIRA
    assert data["closing_salary_kobo"] == balance_of(db) == SALARY - 100_000 * NAIRA
    assert data["closing_wallets_kobo"] == 100_000 * NAIRA
    assert (data["transfers_failed"], data["transfers_succeeded"], data["rules_skipped"]) == (1, 0, 1)
    assert "Salary received: ₦200,000.00 (1 payment)" in note.body

    # Admin presses "run now" twice: still one summary per user per month.
    again = run_tick(providers, first_of_next + timedelta(hours=1), trigger=RunTrigger.ADMIN)
    assert again["monthly_summary"].outcome == "skipped_already_done"
    assert len(notes(db, "monthly_summary")) == 1

    # The API shows the same numbers (the user can also ask for any month).
    live = api.get(f"/v1/me/monthly-summary?month={month}", headers=ready).json()
    assert live["reconciles"] is True and live["complete"] is False
    assert live["salary_received"]["amount_kobo"] == SALARY
    assert live["closing_salary_balance"]["amount_kobo"] == data["closing_salary_kobo"]


async def run_tick_payouts(providers: Providers) -> None:
    session = get_sessionmaker()()
    try:
        from app.services import payouts

        await payouts.process_due(session, lambda _c: providers.payments)
    finally:
        session.close()


def test_monthly_summary_endpoint_validates_the_month(api: TestClient, ada: dict) -> None:
    assert api.get("/v1/me/monthly-summary?month=2026-13", headers=ada).status_code == 422
    assert api.get("/v1/me/monthly-summary?month=nov", headers=ada).status_code == 422
    future = api.get("/v1/me/monthly-summary?month=2099-01", headers=ada)
    assert (future.status_code, future.json()["error"]["code"]) == (422, "month_in_future")
    empty = api.get("/v1/me/monthly-summary", headers=ada).json()
    assert empty["complete"] is False and empty["salary_received"]["amount_kobo"] == 0 and empty["reconciles"]
    assert api.get("/v1/me/monthly-summary").status_code == 401


def test_period_movements_always_add_up(api: TestClient, db: Session, ready: dict, providers: Providers) -> None:
    rent = add_wallet(api, ready, "Rent")
    active_rule(api, ready, rent, percentage_bps=3333, priority=1)
    pay(api, db, providers, 123_457)  # an odd amount: rounding stays in the salary account
    user_id = db.scalar(select(User.id).where(User.email == "ada@example.com"))
    account = ledger.get_salary_account(db, user_id)
    start, end = utcnow() - timedelta(days=1), utcnow() + timedelta(seconds=5)
    moves = ledger.period_movements(db, [account.id], start, end)
    opening = ledger.balances_at(db, [account.id], start)[account.id]
    closing = ledger.balances_at(db, [account.id], end)[account.id]
    db.rollback()
    money_in = sum(v for (_, d), v in moves.items() if d == "in")
    money_out = sum(v for (_, d), v in moves.items() if d == "out")
    assert opening + money_in - money_out == closing == balance_of(db)


# --- Notifications: ownership ------------------------------------------------------------------


def test_users_only_see_and_mark_their_own_notifications(
    api: TestClient,
    db: Session,
    planned: dict,
    outbox,
    providers: Providers,  # noqa: ANN001
) -> None:
    run_tick(providers, at(2027, 3, 10))
    note_id = notes(db, "upcoming_split")[0].id
    bola = signed_in_user(api, outbox, "bola@example.com")
    assert api.get("/v1/notifications", headers=bola).json()["pagination"]["total"] == 0
    assert api.post(f"/v1/notifications/{note_id}/read", headers=bola).status_code == 404
    assert api.post("/v1/notifications/read-all", headers=bola).json() == {"marked_read": 0}

    marked = api.post(f"/v1/notifications/{note_id}/read", headers=planned).json()
    assert marked["read"] is True
    assert api.get("/v1/notifications?unread_only=true", headers=planned).json()["pagination"]["total"] == 0
    assert api.get("/v1/notifications").status_code == 401


# --- Admin endpoints -------------------------------------------------------------------------------


def test_admin_can_run_the_scheduler_and_see_runs(
    api: TestClient, db: Session, ada: dict, providers: Providers
) -> None:
    admin = admin_headers(api, db)
    assert api.post("/v1/admin/scheduler/run", headers=ada).status_code in (401, 403)  # customers can't
    assert api.get("/v1/admin/scheduler/runs", headers=ada).status_code in (401, 403)
    bad = api.post("/v1/admin/scheduler/run", json={"jobs": ["drop_tables"]}, headers=admin)
    assert (bad.status_code, bad.json()["error"]["code"]) == (422, "unknown_job")

    ran = api.post("/v1/admin/scheduler/run", json={"jobs": ["missed_splits"]}, headers=admin)
    assert ran.status_code == 200, ran.text
    assert [(j["job"], j["outcome"]) for j in ran.json()["jobs"]] == [("missed_splits", "succeeded")]
    # Admin runs of money jobs always run (they are idempotent), each with its own row.
    api.post("/v1/admin/scheduler/run", json={"jobs": ["missed_splits"]}, headers=admin)
    runs = api.get("/v1/admin/scheduler/runs?job=missed_splits", headers=admin).json()
    assert runs["pagination"]["total"] == 2 and runs["data"][0]["trigger"] == "admin"

    jobs = api.get("/v1/admin/scheduler/jobs", headers=admin).json()
    assert jobs["timezone"] == "Africa/Lagos" and jobs["tick_endpoint_configured"] is False
    assert {j["name"] for j in jobs["jobs"]} == set(scheduler.JOB_NAMES)
    assert count(db, AuditLog, AuditLog.action == "admin.scheduler_run") == 2
