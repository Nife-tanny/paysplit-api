"""Sign-in sessions: one row per device/browser that is signed in.

How tokens and sessions fit together:
- The ACCESS token (a JWT, 15 minutes) carries the session id ("sid"). Every
  protected request checks that this session still exists and isn't revoked,
  so signing out takes effect immediately, not after the token expires.
- The REFRESH token is a long random string. We store only its SHA-256 hash.
  Each refresh swaps it for a new one ("rotation"). If an OLD refresh token is
  ever used again, someone copied it: we revoke the whole session.

A session belongs to exactly one user OR one admin (the check constraint enforces it).
"""

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, Timestamps, UUIDPrimaryKey


class AuthSession(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "auth_sessions"
    __table_args__ = (CheckConstraint("(user_id IS NULL) <> (admin_id IS NULL)", name="exactly_one_owner"),)

    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    admin_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("admins.id", ondelete="CASCADE"), index=True)
    refresh_token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    # The hash of the refresh token this one replaced; seeing it again means token theft.
    previous_refresh_token_hash: Mapped[str | None] = mapped_column(String(64), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_reason: Mapped[str | None] = mapped_column(String(50))
    # Shown in the "your sessions" list so the user can spot a device they don't recognise.
    ip_address: Mapped[str | None] = mapped_column(String(45))
    user_agent: Mapped[str | None] = mapped_column(String(255))

    @property
    def principal_id(self) -> uuid.UUID:
        owner = self.user_id or self.admin_id
        assert owner is not None  # guaranteed by the check constraint  # noqa: S101
        return owner
