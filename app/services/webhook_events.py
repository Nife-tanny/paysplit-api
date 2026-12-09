"""Recording provider webhooks exactly once (shared by KYC and payment webhooks)."""

import uuid

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.db.base import utcnow
from app.models.webhook_event import WebhookEventRecord
from app.providers.types import WebhookEvent


def claim(db: Session, event: WebhookEvent) -> uuid.UUID | None:
    """Insert the event's row. Returns its id, or None if this exact event was already recorded (a duplicate).

    If another copy of the same event is being processed right now, the INSERT waits for
    that transaction to finish, then inserts nothing. The caller commits.
    """
    return db.scalar(
        insert(WebhookEventRecord)
        .values(
            id=uuid.uuid4(),
            provider=event.provider,
            dedupe_key=event.dedupe_key[:200],
            event_type=event.type.value,
            outcome="received",
            provider_status=(str(event.data.get("status") or "")[:30] or None),
            received_at=utcnow(),
        )
        .on_conflict_do_nothing(constraint="uq_webhook_events_provider_dedupe_key")
        .returning(WebhookEventRecord.id)
    )


def finish(db: Session, record_id: uuid.UUID, outcome: str, target_type: str | None, target_id: uuid.UUID | None):
    record = db.get(WebhookEventRecord, record_id)
    assert record is not None  # noqa: S101 - claimed in this transaction
    record.outcome = outcome[:40]
    if target_id is not None:
        record.target_type, record.target_id = target_type, target_id


def find(db: Session, provider: str, dedupe_key: str) -> WebhookEventRecord | None:
    """The recorded row for this event, if any (read only)."""
    return db.scalars(
        select(WebhookEventRecord).where(
            WebhookEventRecord.provider == provider, WebhookEventRecord.dedupe_key == dedupe_key[:200]
        )
    ).one_or_none()


def record_unmatched(db: Session, event: WebhookEvent, outcome: str) -> str:
    """Record a verified event we can't act on (unknown reference, no id, unreadable body). Commits.

    Why record it at all: a signed event that matches nothing is either a provider test, a probe,
    or a sign that our data is missing something. Keeping one row per event (ids and status
    only) lets an operator see it later, and repeat deliveries are recognised as duplicates.
    Returns the outcome, or "duplicate" if this exact event was already recorded.
    """
    record_id = claim(db, event)
    if record_id is None:
        db.rollback()
        return "duplicate"
    finish(db, record_id, outcome, None, None)
    db.commit()
    return outcome
