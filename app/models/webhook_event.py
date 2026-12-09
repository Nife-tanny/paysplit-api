"""Every provider webhook we accept, recorded once (stage 3: Didit; stage 5: Flutterwave).

Providers retry webhooks, and some send the same event twice on purpose. The
UNIQUE (provider, dedupe_key) constraint is what makes processing idempotent:
the first copy inserts its row and is processed; every later copy finds the row
already there and is answered "duplicate" without touching anything.

Only ids and statuses are kept, never the payload: KYC payloads contain names
and dates of birth, and payment payloads contain account numbers.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UUIDPrimaryKey, utcnow


class WebhookEventRecord(UUIDPrimaryKey, Base):
    __tablename__ = "webhook_events"
    __table_args__ = (UniqueConstraint("provider", "dedupe_key", name="uq_webhook_events_provider_dedupe_key"),)

    provider: Mapped[str] = mapped_column(String(30), nullable=False)
    # The provider's unique id for this event (Didit: event_id, which stays the same on retries).
    dedupe_key: Mapped[str] = mapped_column(String(200), nullable=False)
    event_type: Mapped[str] = mapped_column(String(30), nullable=False)
    # What we did with it: "applied", "ignored_stale", "ignored_unknown_session", ...
    outcome: Mapped[str] = mapped_column(String(40), nullable=False, default="received")
    provider_status: Mapped[str | None] = mapped_column(String(30))
    target_type: Mapped[str | None] = mapped_column(String(30))
    target_id: Mapped[uuid.UUID | None] = mapped_column()
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, server_default=func.now()
    )
