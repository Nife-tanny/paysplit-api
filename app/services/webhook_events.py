"""Recording provider webhooks exactly once (shared by KYC and payment webhooks)."""

import uuid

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
