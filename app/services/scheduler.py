"""The scheduler (stage 8): background jobs that keep money moving and users informed.

Analogy: a night watchman doing rounds. Every ~10 minutes something knocks on the door (the
GitHub Actions schedule calls POST /v1/internal/scheduler/tick). The watchman walks the same
list each time and asks "is anything due?":

  every tick  missed_splits          confirmed salary that never got its split (e.g. a crash) -> split it now
  every tick  payin_reconciliation   admin pay-ins still "pending" -> ask the provider what happened
  every tick  payout_reconciliation  transfers due a retry or a status check -> run the stage 7 worker
  daily       ledger_integrity       re-add the whole ledger; flag any mismatch (log error -> Sentry)
  daily       upcoming_split_reminders  salary expected within 2 days -> in-app reminder (once per date)
  monthly     monthly_summary        last month's numbers for every user who had activity (once per month)

Missed runs: no job depends on running at an exact minute. Each job looks at "what is due as of
now", so if the server slept or GitHub skipped a tick, the next tick catches up: unsplit payments
are still unsplit, due payouts are still due, today's reminders run on the first tick after 8 AM
Lagos, and last month's summary runs on the first tick of the new month.

No duplicates, three layers deep:
1. scheduler_runs has UNIQUE (job, period_key): a daily job runs once per Lagos date, the monthly
   summary once per month, tick jobs once per 5-minute window.
2. A "running" row is a lease: a second tick at the same moment skips the job.
3. The work itself is idempotent anyway: one split per salary payment (UNIQUE), payouts follow the
   stage 7 state machine, and notifications are UNIQUE per (user, event).

This module never imports a provider adapter: it gets `provider_for` (the region router) from
the API layer, like the payout worker does.
"""

import uuid
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo

import anyio
from sqlalchemy import exists, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.logging import get_logger
from app.models.payout import Payout
from app.models.salary import PaymentStatus, SalaryAccount, SalaryAccountStatus, SalaryPayment
from app.models.scheduler import RunStatus, RunTrigger, SchedulerRun
from app.models.split_rule import AllocationType, RuleStatus, SplitRule
from app.models.user import User
from app.providers.email import EmailSender
from app.providers.types import ProviderError
from app.schemas.common import format_kobo
from app.services import ledger, notifications, payins, payouts, split_rules, splits, summaries
from app.services.payouts import ProviderFor
from app.services.salary_date import next_expected_date

logger = get_logger(__name__)

TICK_WINDOW_MINUTES = 5
LEASE = timedelta(minutes=10)  # a job that takes longer than this is assumed crashed
MAX_PERIODIC_ATTEMPTS = 5  # a daily/monthly job that keeps failing stops retrying (an admin can rerun it)
SPLIT_GRACE = timedelta(minutes=2)  # leave freshly confirmed payments to their own webhook-time split
PAYIN_CHECK_AFTER = timedelta(minutes=1)
BATCH = 50


class Cadence(StrEnum):
    TICK = "tick"
    DAILY = "daily"
    MONTHLY = "monthly"


@dataclass
class JobContext:
    now: datetime
    provider_for: ProviderFor
    period_key: str
    email_sender: EmailSender | None = None  # None = emails wait for a tick that has one


JobFn = Callable[[Session, JobContext], Awaitable[dict[str, Any]]]


@dataclass(frozen=True)
class JobSpec:
    name: str
    cadence: Cadence
    run: JobFn
    description: str


@dataclass
class JobReport:
    job: str
    period_key: str | None
    outcome: str  # succeeded / failed / skipped_already_done / skipped_running / skipped_gave_up / not_due
    result: dict[str, Any] = field(default_factory=dict)
    run_id: uuid.UUID | None = None


# ---------------------------------------------------------------------------
# Time windows (always Lagos time for anything a person sees)
# ---------------------------------------------------------------------------


def lagos() -> ZoneInfo:
    return ZoneInfo(get_settings().timezone)


def period_for(cadence: Cadence, now: datetime) -> str | None:
    """Which period a run at `now` belongs to, or None if the job isn't due yet today."""
    if cadence == Cadence.TICK:
        utc = now.astimezone(ZoneInfo("UTC"))
        floored = utc.replace(minute=utc.minute - utc.minute % TICK_WINDOW_MINUTES, second=0, microsecond=0)
        return "tick:" + floored.strftime("%Y-%m-%dT%H:%M")
    local = now.astimezone(lagos())
    if local.hour < get_settings().scheduler_daily_hour:
        return None  # nobody gets a reminder at 1 AM; the first tick after 8 AM does it
    if cadence == Cadence.DAILY:
        return local.date().isoformat()
    return summaries.previous_month(local.date())


# ---------------------------------------------------------------------------
# Claiming a run (the lease)
# ---------------------------------------------------------------------------


def claim(
    db: Session, job: str, period_key: str, trigger: RunTrigger, now: datetime, *, retry_gave_up: bool = False
) -> tuple[SchedulerRun | None, str]:
    """Take the (job, period) row, or explain why not. Returns (run, "") or (None, reason)."""
    lease_until = now + LEASE
    inserted = db.execute(
        insert(SchedulerRun)
        .values(
            id=uuid.uuid4(),
            job=job,
            period_key=period_key,
            trigger=trigger.value,
            status=RunStatus.RUNNING.value,
            attempts=1,
            started_at=now,
            lease_expires_at=lease_until,
            result={},
        )
        .on_conflict_do_nothing(constraint="uq_scheduler_runs_job_period")
        .returning(SchedulerRun.id)
    ).scalar_one_or_none()
    if inserted is not None:
        db.commit()
        return db.get(SchedulerRun, inserted), ""

    # The row exists. Take it over only if it failed, or its runner crashed (lease expired).
    retryable = SchedulerRun.status == RunStatus.FAILED.value
    if not retry_gave_up:
        retryable = retryable & (SchedulerRun.attempts < MAX_PERIODIC_ATTEMPTS)
    crashed = (SchedulerRun.status == RunStatus.RUNNING.value) & (SchedulerRun.lease_expires_at < now)
    taken = db.execute(
        update(SchedulerRun)
        .where(SchedulerRun.job == job, SchedulerRun.period_key == period_key, retryable | crashed)
        .values(
            status=RunStatus.RUNNING.value,
            trigger=trigger.value,
            attempts=SchedulerRun.attempts + 1,
            started_at=now,
            lease_expires_at=lease_until,
            finished_at=None,
            error=None,
        )
        .returning(SchedulerRun.id)
    ).scalar_one_or_none()
    db.commit()
    if taken is not None:
        return db.get(SchedulerRun, taken), ""
    existing = db.scalars(
        select(SchedulerRun).where(SchedulerRun.job == job, SchedulerRun.period_key == period_key)
    ).one()
    db.rollback()
    if existing.status == RunStatus.SUCCEEDED.value:
        return None, "skipped_already_done"
    if existing.status == RunStatus.RUNNING.value:
        return None, "skipped_running"
    return None, "skipped_gave_up"


def _finish(db: Session, run_id: uuid.UUID, status: RunStatus, result: dict[str, Any], error: str | None) -> None:
    db.execute(
        update(SchedulerRun)
        .where(SchedulerRun.id == run_id)
        .values(status=status.value, result=result, error=error, finished_at=func.now())
    )
    db.commit()


# ---------------------------------------------------------------------------
# The jobs
# ---------------------------------------------------------------------------


def _in_thread[T](fn: Callable[[], T]) -> Awaitable[T]:
    """Database work is synchronous: run it in a worker thread so the event loop stays free."""
    return anyio.to_thread.run_sync(fn)


async def missed_splits(db: Session, ctx: JobContext) -> dict[str, Any]:
    """FR-18/FR-28: every confirmed salary payment gets exactly one automatic split. Normally the
    webhook does it within seconds; this catches any that were interrupted (crash, deploy)."""

    def work() -> dict[str, Any]:
        ids = splits.payments_awaiting_split(db, BATCH, confirmed_before=ctx.now - SPLIT_GRACE)
        db.rollback()
        statuses: Counter[str] = Counter()
        for payment_id in ids:
            execution = splits.run_automatic(db, payment_id)
            statuses[execution.status if execution else "not_splittable"] += 1
            logger.warning("split_missed_run_recovered", salary_payment_id=str(payment_id))
        return {"found": len(ids), "by_status": dict(statuses)}

    return await _in_thread(work)


async def payin_reconciliation(db: Session, ctx: JobContext) -> dict[str, Any]:
    """Admin pay-ins whose webhook never came: ask the provider (same as the admin "check" button)."""
    pending = await _in_thread(
        lambda: payins.pending_admin_payins(db, created_before=ctx.now - PAYIN_CHECK_AFTER, limit=BATCH)
    )
    await _in_thread(db.rollback)
    outcomes: Counter[str] = Counter()
    for payment_id, reference, country in pending:
        provider = ctx.provider_for(country)
        try:
            result = await provider.find_payin(reference)
        except ProviderError:
            outcomes["provider_unreachable"] += 1
            continue
        if result is None:
            payment = await _in_thread(lambda pid=payment_id: payins.mark_admin_payin_unknown(db, pid))
            outcomes["failed_not_found" if payment.status == PaymentStatus.FAILED.value else "not_found_yet"] += 1
            continue
        outcome = await _in_thread(lambda r=result: payins.apply_reconciled(db, r))
        outcomes[outcome.outcome] += 1
    return {"checked": len(pending), "outcomes": dict(outcomes)}


async def payout_reconciliation(db: Session, ctx: JobContext) -> dict[str, Any]:
    """FR-28: send due retries and check uncertain transfers with the provider (stage 7 worker)."""
    report = await payouts.process_due(db, ctx.provider_for, source="scheduler")
    return report.as_dict()


async def ledger_integrity(db: Session, ctx: JobContext) -> dict[str, Any]:
    """Scope: "System state is reconciled ...; mismatches are detected and surfaced"."""

    def work() -> dict[str, Any]:
        report = ledger.check_integrity(db)
        needs_review = (
            db.scalar(select(func.count()).select_from(Payout).where(Payout.needs_review_reason.is_not(None))) or 0
        )
        stale_pending = (
            db.scalar(
                select(func.count())
                .select_from(SalaryPayment)
                .where(
                    SalaryPayment.status == PaymentStatus.PENDING.value,
                    SalaryPayment.created_at < ctx.now - timedelta(hours=1),
                )
            )
            or 0
        )
        held = (
            db.scalar(
                select(func.count())
                .select_from(SalaryPayment)
                .where(SalaryPayment.status == PaymentStatus.CONFIRMED.value, SalaryPayment.split_eligible.is_(False))
            )
            or 0
        )
        db.rollback()
        result = {
            "ok": report.ok,
            "transactions_checked": report.transactions_checked,
            "unbalanced_transactions": len(report.unbalanced_transaction_ids),
            "negative_accounts": len(report.negative_account_ids),
            "liabilities_kobo": report.liabilities_kobo,
            "provider_cash_kobo": report.provider_cash_kobo,
            "provider_fees_kobo": report.provider_fees_kobo,
            "payouts_needing_review": int(needs_review),
            "payins_pending_over_1h": int(stale_pending),
            "payments_held_for_review": int(held),
        }
        if not report.ok:
            # logger.error reaches Sentry: a ledger mismatch must wake someone up.
            logger.error("ledger_integrity_failed", **result)
        elif needs_review:
            logger.warning("payouts_need_review", count=int(needs_review))
        return result

    return await _in_thread(work)


def _rule_line(rule: SplitRule) -> str:
    if rule.allocation_type == AllocationType.FIXED.value:
        amount = format_kobo(rule.fixed_amount_kobo or 0, rule.currency)
    else:
        bps = rule.percentage_bps or 0
        amount = f"{bps // 100}.{bps % 100:02d}%".replace(".00%", "%")
    return f"{rule.priority}. {rule.name}: {amount}"


def reminder_candidates(db: Session) -> list[User]:
    """Verified users with an active salary account, an expected salary day and at least one active rule."""
    has_account = exists().where(
        SalaryAccount.user_id == User.id, SalaryAccount.status == SalaryAccountStatus.ACTIVE.value
    )
    has_rule = exists().where(
        SplitRule.user_id == User.id, SplitRule.status == RuleStatus.ACTIVE.value, SplitRule.deleted_at.is_(None)
    )
    return list(
        db.scalars(
            select(User)
            .where(
                User.is_active.is_(True),
                User.kyc_status == "approved",
                User.expected_salary_day.is_not(None),
                has_account,
                has_rule,
            )
            .order_by(User.created_at)
        ).all()
    )


def remind_user(db: Session, user: User, today: date) -> str:
    """Send this user's upcoming-split reminder if one is due. Returns what happened (for counts)."""
    assert user.expected_salary_day is not None  # noqa: S101 - filtered by reminder_candidates
    expected = next_expected_date(user.expected_salary_day, today)
    days_left = (expected - today).days
    if days_left > get_settings().reminder_days_ahead:
        return "not_yet"
    # Salary already arrived early this cycle? Then the split already ran: no reminder.
    zone = lagos()
    cycle_start = datetime.combine(expected - timedelta(days=7), datetime.min.time(), tzinfo=zone)
    arrived = db.scalar(
        select(func.count())
        .select_from(SalaryPayment)
        .where(
            SalaryPayment.user_id == user.id,
            SalaryPayment.status == PaymentStatus.CONFIRMED.value,
            SalaryPayment.confirmed_at >= cycle_start,
        )
    )
    if arrived:
        return "salary_already_received"
    rules = split_rules.active_rules_in_order(db, user.id)
    fixed_total = sum(r.fixed_amount_kobo or 0 for r in rules if r.allocation_type == AllocationType.FIXED.value)
    when = "today" if days_left == 0 else ("tomorrow" if days_left == 1 else f"in {days_left} days")
    shown = rules[:10]
    lines = [
        f"Your salary is expected {when}, on {expected.strftime('%a %d %b %Y')}. This date is an estimate, "
        "not a confirmed payment: nothing moves until the salary actually arrives.",
        f"When it arrives, PaySplit will run your {len(rules)} active rule{'s' if len(rules) != 1 else ''} "
        "in priority order:",
        *(_rule_line(r) for r in shown),
    ]
    if len(rules) > len(shown):
        lines.append(f"...and {len(rules) - len(shown)} more.")
    if fixed_total:
        lines.append(
            f"Fixed amounts add up to {format_kobo(fixed_total, 'NGN')}. A fixed rule that can't be paid in full "
            "is skipped, never paid in part."
        )
    created = notifications.notify(
        db,
        user_id=user.id,
        kind="upcoming_split",
        title=f"Salary expected {when}: your split is ready",
        body="\n".join(lines),
        dedupe_key=f"upcoming_split:{expected.isoformat()}",
        data={
            "expected_date": expected.isoformat(),
            "expected_is_estimate": True,
            "active_rules": len(rules),
            "fixed_total_kobo": fixed_total,
        },
    )
    db.commit()
    return "sent" if created else "already_sent"


async def upcoming_split_reminders(db: Session, ctx: JobContext) -> dict[str, Any]:
    """Scope: "upcoming scheduled split" notification. Display-only date (FR-08): it never moves money."""

    def work() -> dict[str, Any]:
        today = ctx.now.astimezone(lagos()).date()
        counts: Counter[str] = Counter()
        for user in reminder_candidates(db):
            counts[remind_user(db, user, today)] += 1
        db.rollback()
        return {"date": today.isoformat(), **dict(counts)}

    return await _in_thread(work)


def summarise_user(db: Session, user_id: uuid.UUID, month: str, now: datetime) -> str:
    key = f"monthly_summary:{month}"
    if notifications.already_notified(db, user_id, key):
        db.rollback()
        return "already_sent"
    summary = summaries.monthly_summary(db, user_id, month, now)
    if not summary.reconciles:
        logger.error("monthly_summary_does_not_reconcile", user_id=str(user_id), month=month)
    created = notifications.notify(
        db,
        user_id=user_id,
        kind="monthly_summary",
        title=f"Your {summaries.month_label(month)} PaySplit summary",
        body=summary.text(),
        dedupe_key=key,
        data=summary.as_dict(),
    )
    db.commit()
    return "sent" if created else "already_sent"


async def monthly_summary(db: Session, ctx: JobContext) -> dict[str, Any]:
    """Scope/FR-24: a monthly split summary for every user who had money movements last month.
    Each user is committed separately, so a crash halfway resumes where it stopped."""

    def work() -> dict[str, Any]:
        month = ctx.period_key
        start, end = summaries.month_bounds(month)
        counts: Counter[str] = Counter()
        user_ids = summaries.users_with_activity(db, start, end)
        db.rollback()
        for user_id in user_ids:
            counts[summarise_user(db, user_id, month, ctx.now)] += 1
        return {"month": month, "users": len(user_ids), **dict(counts)}

    return await _in_thread(work)


async def notification_emails(db: Session, ctx: JobContext) -> dict[str, Any]:
    """Stage 11: send the queued notification emails (the outbox). Runs LAST in a tick, so the
    reminders and summaries written by this same tick go out straight away."""
    if ctx.email_sender is None:
        return {"skipped": "no_email_sender"}
    sender = ctx.email_sender
    return await _in_thread(lambda: notifications.deliver_pending(db, sender, now=ctx.now))


JOBS: tuple[JobSpec, ...] = (
    JobSpec("missed_splits", Cadence.TICK, missed_splits, "Split confirmed salary payments that have no split yet."),
    JobSpec(
        "payin_reconciliation", Cadence.TICK, payin_reconciliation, "Ask the provider about pending admin pay-ins."
    ),
    JobSpec(
        "payout_reconciliation",
        Cadence.TICK,
        payout_reconciliation,
        "Send due transfer retries and check uncertain transfers with the provider.",
    ),
    JobSpec("ledger_integrity", Cadence.DAILY, ledger_integrity, "Re-check the whole ledger and flag mismatches."),
    JobSpec(
        "upcoming_split_reminders",
        Cadence.DAILY,
        upcoming_split_reminders,
        "Remind users whose salary is expected within the next days.",
    ),
    JobSpec("monthly_summary", Cadence.MONTHLY, monthly_summary, "Last month's split summary for every active user."),
    JobSpec(
        "notification_emails",
        Cadence.TICK,
        notification_emails,
        "Send queued notification emails and retry failed ones.",
    ),
)
JOB_NAMES = tuple(spec.name for spec in JOBS)


# ---------------------------------------------------------------------------
# One tick
# ---------------------------------------------------------------------------


async def run_one(
    db: Session,
    spec: JobSpec,
    *,
    now: datetime,
    provider_for: ProviderFor,
    trigger: RunTrigger,
    email_sender: EmailSender | None = None,
) -> JobReport:
    period_key = period_for(spec.cadence, now)
    if spec.cadence == Cadence.TICK and trigger == RunTrigger.ADMIN:
        # An admin's "run now" always runs the money jobs (they are idempotent), with its own row.
        period_key = f"admin:{now.astimezone(ZoneInfo('UTC')):%Y-%m-%dT%H:%M:%S}:{uuid.uuid4().hex[:6]}"
    if period_key is None:
        return JobReport(spec.name, None, "not_due")
    run, reason = await _in_thread(
        lambda: claim(db, spec.name, period_key, trigger, now, retry_gave_up=trigger == RunTrigger.ADMIN)
    )
    if run is None:
        return JobReport(spec.name, period_key, reason)
    try:
        context = JobContext(now=now, provider_for=provider_for, period_key=period_key, email_sender=email_sender)
        result = await spec.run(db, context)
    except Exception as exc:  # noqa: BLE001 - recorded on the run row and logged; the next tick retries
        await _in_thread(db.rollback)
        logger.exception("scheduler_job_failed", job=spec.name, period_key=period_key)
        error = type(exc).__name__
        await _in_thread(lambda: _finish(db, run.id, RunStatus.FAILED, {}, error))
        return JobReport(spec.name, period_key, "failed", {"error": error}, run.id)
    await _in_thread(lambda: _finish(db, run.id, RunStatus.SUCCEEDED, result, None))
    return JobReport(spec.name, period_key, "succeeded", result, run.id)


async def tick(
    db: Session,
    provider_for: ProviderFor,
    *,
    trigger: RunTrigger,
    now: datetime,
    only: list[str] | None = None,
    email_sender: EmailSender | None = None,
) -> list[JobReport]:
    """Run every due job once, in order. One job failing never stops the others."""
    reports = []
    for spec in JOBS:
        if only and spec.name not in only:
            continue
        reports.append(
            await run_one(db, spec, now=now, provider_for=provider_for, trigger=trigger, email_sender=email_sender)
        )
    logger.info("scheduler_tick", trigger=trigger.value, outcomes={r.job: r.outcome for r in reports})
    return reports


def list_runs(
    db: Session, *, job: str | None, status: RunStatus | None, limit: int, offset: int
) -> tuple[list[SchedulerRun], int]:
    filters: list[Any] = []
    if job:
        filters.append(SchedulerRun.job == job)
    if status:
        filters.append(SchedulerRun.status == status.value)
    total = db.scalar(select(func.count()).select_from(SchedulerRun).where(*filters)) or 0
    rows = db.scalars(
        select(SchedulerRun)
        .where(*filters)
        .order_by(SchedulerRun.started_at.desc(), SchedulerRun.id)
        .limit(limit)
        .offset(offset)
    ).all()
    return list(rows), int(total)


def last_runs(db: Session) -> dict[str, SchedulerRun]:
    """The newest run of each job (for the admin jobs overview)."""
    latest: dict[str, SchedulerRun] = {}
    for name in JOB_NAMES:
        row = db.scalars(
            select(SchedulerRun).where(SchedulerRun.job == name).order_by(SchedulerRun.started_at.desc()).limit(1)
        ).first()
        if row is not None:
            latest[name] = row
    return latest
