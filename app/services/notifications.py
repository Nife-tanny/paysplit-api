"""Notifications: one record per event, shown in the app and (optionally) emailed.

How it works (stage 8 built the store, stage 11 adds email and preferences):
1. Something happens (salary arrives, a transfer fails, a new sign-in...). The code that made the
   change calls notify() in the SAME database transaction, so the notification exists if and only
   if the change was saved. That row is the in-app notification.
2. notify() decides right then whether the event also gets an email: mandatory notices always do;
   optional ones only if the user hasn't turned that kind of email off. The row is marked
   email_status = "pending" (or "skipped").
3. deliver_pending() (run on every scheduler tick, and in the background right after a request
   or webhook) sends the pending emails and records the result. A failed send is retried later.
   This is called an **outbox**: the database remembers what must be sent, so an email provider
   outage delays emails but never loses them, and never undoes the money change.

notify() is idempotent: the same (user, dedupe_key) is stored once, so a job or webhook that
runs twice can't notify (or email) twice (FR-24 "duplicate notifications for the same event are avoided").
No sensitive data in notifications (FR-24): amounts, names the user chose ("Mum", "Rent"), bank
name and the last 4 digits of an account at most. Never BVN/NIN, full account numbers or provider error text.
"""

import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.core.logging import get_logger
from app.db.base import utcnow
from app.models.notification import Notification, NotificationPreference
from app.models.user import User
from app.providers.email import EmailSender, EmailSendError
from app.services import emails

logger = get_logger(__name__)


class Category(StrEnum):
    SECURITY = "security"  # new sign-in alerts (mandatory)
    VERIFICATION = "verification"  # identity verification results (mandatory)
    SALARY = "salary"
    SPLITS = "splits"
    TRANSFERS = "transfers"
    RECEIPTS = "receipts"
    REMINDERS = "reminders"
    SUMMARIES = "summaries"


# The optional categories a user can switch off, and the preference column that holds each switch.
PREFERENCE_FIELDS: dict[Category, str] = {
    Category.SALARY: "email_salary",
    Category.SPLITS: "email_splits",
    Category.TRANSFERS: "email_transfers",
    Category.RECEIPTS: "email_receipts",
    Category.REMINDERS: "email_reminders",
    Category.SUMMARIES: "email_summaries",
}
CATEGORY_DESCRIPTIONS: dict[Category, str] = {
    Category.SECURITY: "New sign-in alerts. Always sent.",
    Category.VERIFICATION: "Identity verification results. Always sent.",
    Category.SALARY: "Salary received in your salary account.",
    Category.SPLITS: "Split results (full or partial) and rules skipped for insufficient funds.",
    Category.TRANSFERS: "A transfer is being retried. (A transfer that finally failed is always sent.)",
    Category.RECEIPTS: "A receipt for each successful transfer to a beneficiary.",
    Category.REMINDERS: "Your salary is expected soon and your split is ready.",
    Category.SUMMARIES: "Your monthly split summary.",
}


@dataclass(frozen=True)
class KindSpec:
    category: Category
    mandatory: bool  # security, legal and service notices: sent whatever the preferences say (FR-24)


KINDS: dict[str, KindSpec] = {
    "new_login": KindSpec(Category.SECURITY, mandatory=True),
    "verification_result": KindSpec(Category.VERIFICATION, mandatory=True),
    "salary_received": KindSpec(Category.SALARY, mandatory=False),
    "split_executed": KindSpec(Category.SPLITS, mandatory=False),
    "insufficient_funds": KindSpec(Category.SPLITS, mandatory=False),
    "transfer_retrying": KindSpec(Category.TRANSFERS, mandatory=False),
    # Money the user meant to send did not arrive: a service notice they must act on, so always sent.
    "transfer_failed": KindSpec(Category.TRANSFERS, mandatory=True),
    "transfer_receipt": KindSpec(Category.RECEIPTS, mandatory=False),
    "upcoming_split": KindSpec(Category.REMINDERS, mandatory=False),
    "monthly_summary": KindSpec(Category.SUMMARIES, mandatory=False),
}

# Email delivery tuning.
EMAIL_BATCH = 50
MAX_EMAIL_ATTEMPTS = 5
EMAIL_RETRY_DELAYS = (timedelta(minutes=1), timedelta(minutes=5), timedelta(minutes=15), timedelta(hours=1))
# A row stays "sending" while one worker sends it. If that worker crashes, another takes over after this.
SENDING_LEASE = timedelta(minutes=10)


class EmailStatus(StrEnum):
    PENDING = "pending"
    SENDING = "sending"
    SENT = "sent"
    FAILED = "failed"
    SKIPPED = "skipped"


# ---------------------------------------------------------------------------
# Preferences
# ---------------------------------------------------------------------------


def preferences_for(db: Session, user_id: uuid.UUID) -> dict[Category, bool]:
    """The user's optional email switches. No row yet = everything on."""
    row = db.get(NotificationPreference, user_id)
    return {category: (getattr(row, field) if row else True) for category, field in PREFERENCE_FIELDS.items()}


def preference_row(db: Session, user_id: uuid.UUID) -> NotificationPreference | None:
    return db.get(NotificationPreference, user_id)


def update_preferences(db: Session, user_id: uuid.UUID, changes: dict[Category, bool]) -> dict[str, bool]:
    """Apply changes (only optional categories). Returns what actually changed. The caller audits and commits."""
    for category in changes:
        if category not in PREFERENCE_FIELDS:
            raise AppError(
                "notification_mandatory",
                f"{category.value} notifications are mandatory and can't be turned off.",
                422,
                details={"category": category.value},
            )
    row = db.get(NotificationPreference, user_id, with_for_update=True)
    if row is None:
        row = NotificationPreference(user_id=user_id, **{field: True for field in PREFERENCE_FIELDS.values()})
        db.add(row)
    changed: dict[str, bool] = {}
    for category, enabled in changes.items():
        field = PREFERENCE_FIELDS[category]
        if getattr(row, field) != enabled:
            setattr(row, field, enabled)
            changed[category.value] = enabled
    if changed:
        row.updated_at = utcnow()
    db.flush()
    return changed


def email_wanted(db: Session, user_id: uuid.UUID, spec: KindSpec) -> bool:
    if spec.mandatory:
        return True
    return preferences_for(db, user_id)[spec.category]


# ---------------------------------------------------------------------------
# Creating notifications
# ---------------------------------------------------------------------------


def notify(
    db: Session,
    *,
    user_id: uuid.UUID,
    kind: str,
    title: str,
    body: str,
    dedupe_key: str,
    data: dict[str, Any] | None = None,
) -> uuid.UUID | None:
    """Store a notification (and queue its email if wanted). Returns its id, or None if this
    event was already notified. The caller commits (so it is saved together with the change it describes)."""
    spec = KINDS[kind]  # an unknown kind is a programming error: fail loudly in tests
    now = utcnow()
    wants_email = email_wanted(db, user_id, spec)
    statement = (
        insert(Notification)
        .values(
            id=uuid.uuid4(),
            user_id=user_id,
            kind=kind,
            category=spec.category.value,
            mandatory=spec.mandatory,
            title=title[:150],
            body=body[:2000],
            data=data or {},
            dedupe_key=dedupe_key[:120],
            email_status=EmailStatus.PENDING.value if wants_email else EmailStatus.SKIPPED.value,
            email_next_attempt_at=now if wants_email else None,
            email_error=None if wants_email else "turned_off_by_user",
        )
        .on_conflict_do_nothing(constraint="uq_notifications_user_dedupe")
        .returning(Notification.id)
    )
    return db.execute(statement).scalar_one_or_none()


def notify_safely(db: Session, **kwargs: Any) -> uuid.UUID | None:
    """notify() inside a SAVEPOINT. Used by money code: if writing the notification fails for any
    reason, only the notification is lost (and logged); the payment, split or transfer is still
    saved. "Notification preferences do not change the execution or status of financial
    transactions" (FR-24), and neither does a notification bug."""
    try:
        with db.begin_nested():
            return notify(db, **kwargs)
    except Exception:  # noqa: BLE001 - see docstring
        logger.exception("notification_failed", kind=kwargs.get("kind"))
        return None


def already_notified(db: Session, user_id: uuid.UUID, dedupe_key: str) -> bool:
    return (
        db.scalar(
            select(func.count())
            .select_from(Notification)
            .where(Notification.user_id == user_id, Notification.dedupe_key == dedupe_key)
        )
        or 0
    ) > 0


def list_for_user(
    db: Session,
    user_id: uuid.UUID,
    *,
    unread_only: bool,
    kind: str | None,
    limit: int,
    offset: int,
    category: str | None = None,
) -> tuple[list[Notification], int, int]:
    """Newest first. Returns (rows, total matching, unread count)."""
    filters: list[Any] = [Notification.user_id == user_id]
    if category:
        filters.append(Notification.category == category)
    if unread_only:
        filters.append(Notification.read_at.is_(None))
    if kind:
        filters.append(Notification.kind == kind)
    total = db.scalar(select(func.count()).select_from(Notification).where(*filters)) or 0
    unread = (
        db.scalar(
            select(func.count())
            .select_from(Notification)
            .where(Notification.user_id == user_id, Notification.read_at.is_(None))
        )
        or 0
    )
    rows = db.scalars(
        select(Notification)
        .where(*filters)
        .order_by(Notification.created_at.desc(), Notification.id)
        .limit(limit)
        .offset(offset)
    ).all()
    return list(rows), int(total), int(unread)


def mark_read(db: Session, user_id: uuid.UUID, notification_id: uuid.UUID) -> Notification:
    # Filtering by user_id too: another user's notification answers 404, exactly like a missing one.
    row = db.scalars(
        select(Notification).where(Notification.id == notification_id, Notification.user_id == user_id)
    ).one_or_none()
    if row is None:
        raise AppError("not_found", "Notification not found.", status_code=404)
    if row.read_at is None:
        row.read_at = utcnow()
        db.commit()
    return row


def mark_all_read(db: Session, user_id: uuid.UUID) -> int:
    result = db.execute(
        update(Notification)
        .where(Notification.user_id == user_id, Notification.read_at.is_(None))
        .values(read_at=utcnow())
    )
    db.commit()
    return int(result.rowcount or 0)


# ---------------------------------------------------------------------------
# Email delivery (the outbox worker)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EmailJob:
    notification_id: uuid.UUID
    kind: str
    title: str
    body: str
    mandatory: bool
    attempt: int
    to_email: str | None  # None = the account is disabled: don't email it
    first_name: str


def claim_emails(db: Session, *, now: datetime, limit: int = EMAIL_BATCH) -> list[EmailJob]:
    """Take up to `limit` due emails and mark them "sending" (committed), so a second worker
    running at the same moment skips them (FOR UPDATE SKIP LOCKED) and nothing is sent twice.
    A row left "sending" by a crashed worker becomes due again when its lease runs out."""
    rows = db.execute(
        select(Notification, User.email, User.first_name, User.is_active)
        .join(User, User.id == Notification.user_id)
        .where(
            Notification.email_status.in_([EmailStatus.PENDING.value, EmailStatus.SENDING.value]),
            Notification.email_next_attempt_at <= now,
        )
        .order_by(Notification.email_next_attempt_at, Notification.id)
        .limit(limit)
        .with_for_update(of=Notification, skip_locked=True)
    ).all()
    jobs: list[EmailJob] = []
    for row, email, first_name, is_active in rows:
        row.email_status = EmailStatus.SENDING.value
        row.email_attempts += 1
        row.email_next_attempt_at = now + SENDING_LEASE
        jobs.append(
            EmailJob(
                notification_id=row.id,
                kind=row.kind,
                title=row.title,
                body=row.body,
                mandatory=row.mandatory,
                attempt=row.email_attempts,
                to_email=email if is_active else None,
                first_name=first_name,
            )
        )
    db.commit()
    return jobs


def _send(sender: EmailSender, job: EmailJob) -> tuple[EmailStatus, str | None, str | None]:
    """Returns (new status, provider message id, error code). Never raises."""
    if job.to_email is None:
        return EmailStatus.SKIPPED, None, "account_disabled"
    message = emails.notification_email(
        job.to_email, job.first_name, title=job.title, body=job.body, kind=job.kind, mandatory=job.mandatory
    )
    try:
        return EmailStatus.SENT, sender.send(message)[:100], None
    except EmailSendError:
        return EmailStatus.PENDING, None, "provider_error"
    except Exception as exc:  # noqa: BLE001 - one bad email must not stop the batch
        return EmailStatus.PENDING, None, type(exc).__name__[:60]


def record_email_result(
    db: Session, job: EmailJob, status: EmailStatus, message_id: str | None, error: str | None, now: datetime
) -> str:
    row = db.get(Notification, job.notification_id, with_for_update=True)
    assert row is not None  # noqa: S101
    if row.email_status != EmailStatus.SENDING.value or row.email_attempts != job.attempt:
        db.rollback()  # another worker took it over after our lease ran out: its result wins
        return "superseded"
    outcome = status.value
    if status is EmailStatus.SENT:
        row.email_sent_at, row.email_message_id, row.email_next_attempt_at, row.email_error = (
            now,
            message_id,
            None,
            None,
        )
    elif status is EmailStatus.SKIPPED:
        row.email_next_attempt_at, row.email_error = None, error
    elif job.attempt >= MAX_EMAIL_ATTEMPTS:
        status, outcome = EmailStatus.FAILED, "failed"
        row.email_next_attempt_at, row.email_error = None, error
    else:
        outcome = "retry_scheduled"
        row.email_next_attempt_at = now + EMAIL_RETRY_DELAYS[min(job.attempt - 1, len(EMAIL_RETRY_DELAYS) - 1)]
        row.email_error = error
    row.email_status = status.value
    db.commit()
    log = logger.info if status is EmailStatus.SENT else logger.warning
    # The kind and the outcome only: never the address or the content.
    log("notification_email", kind=job.kind, outcome=outcome, attempt=job.attempt, error=error)
    return outcome


def deliver_pending(
    db: Session, sender: EmailSender, *, now: datetime | None = None, limit: int = EMAIL_BATCH
) -> dict[str, int]:
    """Send every due email (one batch). Safe to run from several places at once. Synchronous:
    call it from a worker thread."""
    when = now or utcnow()
    counts: Counter[str] = Counter()
    for job in claim_emails(db, now=when, limit=limit):
        status, message_id, error = _send(sender, job)
        counts[record_email_result(db, job, status, message_id, error, when)] += 1
    return dict(counts)


def deliver_in_background(sender: EmailSender) -> None:
    """Started after a request or webhook that may have created notifications, so emails go
    out within seconds instead of at the next scheduler tick. Uses its own database session."""
    from app.db.session import get_sessionmaker

    db = get_sessionmaker()()
    try:
        deliver_pending(db, sender)
    except Exception:  # noqa: BLE001 - logged; the scheduler tick sends them later
        db.rollback()
        logger.exception("notification_email_worker_failed")
    finally:
        db.close()


def email_counts(db: Session) -> dict[str, int]:
    """Emails by status (for the admin dashboard)."""
    rows = db.execute(select(Notification.email_status, func.count()).group_by(Notification.email_status)).all()
    return {status: int(count) for status, count in rows}
