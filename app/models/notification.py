"""In-app notifications (stage 8 creates the store; stage 11 adds email delivery and preferences).

UNIQUE (user_id, dedupe_key) means one notification per event, even if the scheduler or a
webhook handler runs twice: "Duplicate notifications for the same event are avoided" (FR-24).
Examples of dedupe keys: "upcoming_split:2026-12-25", "monthly_summary:2026-11".

No sensitive identity or account data in title/body/data (FR-24): names the user chose
("Mum", "Rent") and amounts only, never BVN/NIN or full account numbers.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, Timestamps, UUIDPrimaryKey


class Notification(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "notifications"
    __table_args__ = (
        UniqueConstraint("user_id", "dedupe_key", name="uq_notifications_user_dedupe"),
        Index("ix_notifications_user_created", "user_id", "created_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    # e.g. upcoming_split, monthly_summary (stage 11 adds the rest; see services/notifications.py)
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    title: Mapped[str] = mapped_column(String(150), nullable=False)
    body: Mapped[str] = mapped_column(String(2000), nullable=False)
    data: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    dedupe_key: Mapped[str] = mapped_column(String(120), nullable=False)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
