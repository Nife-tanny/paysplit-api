"""Customer accounts (people who sign up through the public API)."""

from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, Integer, SmallInteger, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, Timestamps, UUIDPrimaryKey
from app.models.kyc import KYC_STATUS_SQL, KycStatus


class User(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "users"
    __table_args__ = (
        # Emails are stored lower-case so "Ada@x.com" and "ada@x.com" are the same account.
        CheckConstraint("email = lower(email)", name="email_lowercase"),
        CheckConstraint(f"kyc_status IN ({KYC_STATUS_SQL})", name="kyc_status_valid"),
        # ISO 3166-1 alpha-2 (e.g. "NG") and E.164 phone numbers (e.g. "+2348031234567").
        CheckConstraint("country IS NULL OR country ~ '^[A-Z]{2}$'", name="country_code"),
        CheckConstraint("phone_e164 IS NULL OR phone_e164 ~ '^[+][1-9][0-9]{6,14}$'", name="phone_e164_format"),
        CheckConstraint(
            "expected_salary_day IS NULL OR expected_salary_day BETWEEN 1 AND 31", name="expected_salary_day_range"
        ),
    )

    email: Mapped[str] = mapped_column(String(320), unique=True, nullable=False)
    first_name: Mapped[str] = mapped_column(String(100), nullable=False)
    last_name: Mapped[str] = mapped_column(String(100), nullable=False)
    # Argon2id hash. The plain password is never stored or logged.
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    email_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    # Brute-force protection: counts wrong passwords in a row; reset on success.
    failed_login_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    password_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # --- Profile (FR-03), set in stage 3 ---
    country: Mapped[str | None] = mapped_column(String(2))
    phone_e164: Mapped[str | None] = mapped_column(String(16))
    profile_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # --- Verification (FR-05) ---
    # A copy of the newest verification's status, kept on the user so every
    # restricted endpoint can check eligibility without extra queries. It is only
    # ever changed by app/services/kyc.py, in the same transaction as the verification.
    kyc_status: Mapped[str] = mapped_column(
        String(30), nullable=False, default=KycStatus.NOT_STARTED.value, server_default=KycStatus.NOT_STARTED.value
    )
    kyc_status_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    kyc_approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # --- Expected salary date (FR-08), stage 4 ---
    # Day of the month (1-31) the user expects salary. Display only: it NEVER triggers a split.
    expected_salary_day: Mapped[int | None] = mapped_column(SmallInteger)

    @property
    def is_email_verified(self) -> bool:
        return self.email_verified_at is not None

    @property
    def has_profile(self) -> bool:
        return self.country is not None and self.phone_e164 is not None

    @property
    def is_kyc_approved(self) -> bool:
        return self.kyc_status == KycStatus.APPROVED.value
