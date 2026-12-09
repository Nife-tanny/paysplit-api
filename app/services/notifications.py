"""In-app notifications: create once per event, list, mark as read.

Stage 8 uses this for upcoming-split reminders and the monthly summary. Stage 11 adds the
email channel, user preferences and the other events (salary received, split executed, ...).

notify() is idempotent: the same (user, dedupe_key) is stored once, so a job or webhook that
runs twice can't notify twice (FR-24 "duplicate notifications for the same event are avoided").
"""

import uuid
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.db.base import utcnow
from app.models.notification import Notification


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
    """Store a notification. Returns its id, or None if this event was already notified.
    The caller commits (so the notification is saved together with the change it describes)."""
    statement = (
        insert(Notification)
        .values(
            id=uuid.uuid4(),
            user_id=user_id,
            kind=kind,
            title=title[:150],
            body=body[:2000],
            data=data or {},
            dedupe_key=dedupe_key,
        )
        .on_conflict_do_nothing(constraint="uq_notifications_user_dedupe")
        .returning(Notification.id)
    )
    return db.execute(statement).scalar_one_or_none()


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
    db: Session, user_id: uuid.UUID, *, unread_only: bool, kind: str | None, limit: int, offset: int
) -> tuple[list[Notification], int, int]:
    """Newest first. Returns (rows, total matching, unread count)."""
    filters: list[Any] = [Notification.user_id == user_id]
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
