"""In-app notifications + their email copy (stage 8 created the store; stage 11 adds email and preferences).

UNIQUE (user_id, dedupe_key) means one notification per event, even if the scheduler or a
webhook handler runs twice: "Duplicate notifications for the same event are avoided" (FR-24).
Examples of dedupe keys: "upcoming_split:2026-12-25", "monthly_summary:2026-11".

No sensitive identity or account data in title/body/data (FR-24): names the user chose
("Mum", "Rent") and amounts only, never BVN/NIN or full account numbers.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, Timestamps, UUIDPrimaryKey, utcnow


class Notification(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "notifications"
    __table_args__ = (
        UniqueConstraint("user_id", "dedupe_key", name="uq_notifications_user_dedupe"),
        Index("ix_notifications_user_created", "user_id", "created_at"),
        # The email worker looks for "pending emails that are due" on every run.
        Index("ix_notifications_email_due", "email_status", "email_next_attempt_at"),
        CheckConstraint(
            "email_status IN ('pending', 'sending', 'sent', 'failed', 'skipped')", name="ck_notifications_email_status"
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    # What happened, e.g. salary_received, transfer_failed (the full list: services/notifications.KINDS)
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    # The preference group the kind belongs to (what a user can turn off), e.g. "salary", "security".
    category: Mapped[str] = mapped_column(String(30), nullable=False, default="general", server_default="general")
    # Security and service notices are sent whatever the preferences say (FR-24).
    mandatory: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    title: Mapped[str] = mapped_column(String(150), nullable=False)
    body: Mapped[str] = mapped_column(String(2000), nullable=False)
    data: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    dedupe_key: Mapped[str] = mapped_column(String(120), nullable=False)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # --- The email copy (an "outbox": the row is written with the event, the email is sent after) ---
    # pending -> sending -> sent | failed;  skipped = the user turned this email off (or no address).
    email_status: Mapped[str] = mapped_column(String(10), nullable=False, default="skipped", server_default="skipped")
    email_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    email_next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    email_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    email_message_id: Mapped[str | None] = mapped_column(String(100))
    email_error: Mapped[str | None] = mapped_column(String(60))  # a short code, never the address


class NotificationPreference(Base):
    """Which OPTIONAL emails a user wants (FR-24). One row per user, created on first change;
    no row = everything on. In-app notifications are always kept (they are the user's record),
    and mandatory notices ignore these switches. Preferences never change how money moves."""

    __tablename__ = "notification_preferences"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    email_salary: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    email_splits: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    email_transfers: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    email_receipts: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    email_reminders: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    email_summaries: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )
