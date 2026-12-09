"""Single-use tokens sent by email: email verification and password reset.

Only the SHA-256 hash of the token is stored. If the database leaked, the
hashes could not be used to verify an email or reset a password.
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, Timestamps, UUIDPrimaryKey


class TokenPurpose(StrEnum):
    EMAIL_VERIFICATION = "email_verification"
    PASSWORD_RESET = "password_reset"  # noqa: S105 - a label, not a password


class OneTimeToken(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "one_time_tokens"
    __table_args__ = (
        CheckConstraint("(user_id IS NULL) <> (admin_id IS NULL)", name="exactly_one_owner"),
        CheckConstraint("purpose IN ('email_verification', 'password_reset')", name="purpose_valid"),
    )

    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    admin_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("admins.id", ondelete="CASCADE"), index=True)
    purpose: Mapped[str] = mapped_column(String(30), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
