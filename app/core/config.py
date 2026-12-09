"""Application settings, loaded from environment variables.

Why pydantic-settings: every setting is typed and validated at start-up, so a
missing or malformed value fails fast instead of breaking a request later.

Secrets use SecretStr: printing or logging the settings object shows
'**********' instead of the real value. You must call .get_secret_value()
on purpose to read one, which makes accidental leaks much harder.
"""

import os
import secrets
from functools import lru_cache
from typing import Literal

from pydantic import SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# The test suite never reads .env: it could hold your REAL database URL, and tests empty tables.
_ENV_FILE = None if os.environ.get("ENVIRONMENT") == "test" else ".env"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=_ENV_FILE, env_file_encoding="utf-8", extra="ignore")

    # --- General ---
    app_name: str = "PaySplit API"
    environment: Literal["local", "test", "production"] = "local"
    log_level: str = "INFO"
    # Scheduling and "expected salary date" are always computed in Lagos time.
    timezone: str = "Africa/Lagos"

    # Public URL of this API, used to build links in emails (e.g. the verify-email link).
    # On Render, RENDER_EXTERNAL_URL is set automatically and used when this is empty.
    public_base_url: str | None = None
    render_external_url: str | None = None

    # --- Database ---
    # DATABASE_URL: direct connection, used by migrations (Alembic).
    # DATABASE_URL_POOLED: Neon's connection pooler, used by the running app.
    database_url: SecretStr | None = None
    database_url_pooled: SecretStr | None = None

    # --- Auth ---
    # Signs access tokens (JWT). MUST be set in production; Render generates one (render.yaml).
    jwt_secret_key: SecretStr | None = None
    access_token_minutes: int = 15
    # A session (and its refresh token) ends after this long, even if it is used every day.
    user_session_days: int = 30
    # Admins get shorter sessions: their accounts can see every user's data.
    admin_session_hours: int = 12
    email_verification_hours: int = 24
    password_reset_minutes: int = 30
    # Account lockout: this many wrong passwords in a row locks sign-in for lockout_minutes.
    max_failed_logins: int = 5
    lockout_minutes: int = 15
    # Turn the in-memory rate limiter off only for special cases (tests switch it on and off).
    rate_limit_enabled: bool = True
    # Optional: a header set by the hosting edge that holds the real client IP and that
    # clients can't fake (e.g. "CF-Connecting-IP" behind Cloudflare). Empty = use the
    # address uvicorn derives from X-Forwarded-For. See docs/decisions.md (client IP).
    client_ip_header: str | None = None

    # --- Paystack (test mode) ---
    paystack_secret_key: SecretStr | None = None
    paystack_public_key: SecretStr | None = None

    # --- Flutterwave (test mode): salary virtual accounts and payouts ---
    flutterwave_secret_key: SecretStr | None = None
    flutterwave_public_key: SecretStr | None = None
    flutterwave_encryption_key: SecretStr | None = None
    # The "secret hash" you type in Flutterwave's dashboard (Settings > Webhooks). Flutterwave sends
    # it back in the verif-hash header of every webhook; anything without it is refused.
    flutterwave_secret_hash: SecretStr | None = None
    # SANDBOX ONLY (Nife's decision pending/approved in stage 5): Didit's sandbox "simulate" approves
    # users without returning a BVN/NIN, and Flutterwave needs one for a salary account. When set,
    # AND the Flutterwave key is a TEST key, this fake NIN is used for users whose verification
    # returned no number. Labelled in the API response and audit log. Never set it in a live setup.
    sandbox_test_nin: SecretStr | None = None
    # Fixie static-IP proxy (stage 7, Nife's decision): Flutterwave only accepts transfer calls from
    # whitelisted IPs, and Render's outbound IPs aren't fixed. ONLY transfer-create and
    # transfer-status calls go through it (free plan: 500 requests/month). It holds a password, so
    # it is a SecretStr: never logged or printed. If it is missing, transfers fail with
    # proxy_not_configured; they never fall back to going direct.
    fixie_url: SecretStr | None = None
    # TEST KEYS ONLY: Flutterwave test transfers stay "pending" forever unless the reference ends
    # with a mock suffix. success -> _PMCKDU_1 (succeeds after ~1 minute), failure -> _PMCK_ST_FDU_1
    # (fails after ~1 minute), none -> no suffix. Ignored with a live key.
    flutterwave_test_transfer_mock: Literal["success", "failure", "none"] = "success"

    # Which Flutterwave API sends PAYOUTS (Dec 9, see decisions.md). v3 = the same test account as
    # salary accounts and pay-ins (needs Flutterwave to enable transfers on it). v4 = Flutterwave's
    # separate v4 developer sandbox, whose mock transfers are driven by the X-Scenario-Key header.
    # Salary accounts, pay-ins and lookups always stay on v3.
    flutterwave_payout_api: Literal["v3", "v4"] = "v3"
    # v4 developer sandbox credentials (its dashboard > API Credentials). Only used when
    # FLUTTERWAVE_PAYOUT_API=v4. The client id + secret are swapped for a 10-minute access token.
    flutterwave_v4_client_id: SecretStr | None = None
    flutterwave_v4_client_secret: SecretStr | None = None
    # Shown next to the v4 credentials; not needed for bank payouts (kept so the set is complete).
    flutterwave_v4_encryption_key: SecretStr | None = None
    # The secret hash typed in the v4 dashboard's webhook settings. v4 signs each webhook body with
    # it (HMAC-SHA256, base64) in the flutterwave-signature header.
    flutterwave_v4_secret_hash: SecretStr | None = None
    flutterwave_v4_base_url: str = "https://developersandbox-api.flutterwave.com"
    flutterwave_v4_token_url: str = "https://idp.flutterwave.com/realms/flutterwave/protocol/openid-connect/token"  # noqa: S105 (a URL)
    # True (default) keeps Nife's stage 7 rule: v4 transfer + status calls go through Fixie too, and
    # are refused if FIXIE_URL is missing. Set false ONLY if the v4 sandbox turns out to have no IP
    # whitelisting (then the calls go direct and save Fixie's 500 requests/month).
    flutterwave_v4_use_proxy: bool = True

    # Who answers "whose account is this?" for beneficiaries (FR-12), and who is asked when
    # the first one can't answer. Nife's decision (stage 4): Flutterwave first, Paystack fallback.
    account_lookup_provider: Literal["paystack", "flutterwave"] = "flutterwave"
    account_lookup_fallback: Literal["paystack", "flutterwave", "none"] = "paystack"

    # --- Didit (KYC sandbox) ---
    didit_api_key: SecretStr | None = None
    didit_workflow_id: str | None = None
    didit_webhook_secret: SecretStr | None = None
    didit_base_url: str = "https://verification.didit.me"

    # --- KYC rules ---
    # Where Didit sends the user's browser after the hosted flow. Empty = PaySplit's own
    # GET /v1/kyc/return page on base_url (a simple "you can close this page" answer).
    kyc_callback_url: str | None = None
    # Each Nigerian BVN/NIN lookup costs money on a live account, so attempts are capped.
    kyc_max_attempts: int = 5

    # --- Brevo (transactional email over HTTPS; SMTP ports are blocked on Render free) ---
    brevo_api_key: SecretStr | None = None
    brevo_sender_email: str | None = None

    # --- Scheduler (stage 8) ---
    # Shared secret for POST /v1/internal/scheduler/tick. The GitHub Actions schedule sends it in
    # the X-Scheduler-Token header (repo secret SCHEDULER_TOKEN). Empty = the tick endpoint answers
    # 503 scheduler_not_configured: it is never open to the public. Use 32+ random characters.
    scheduler_token: SecretStr | None = None
    # Daily and monthly jobs (reminders, summary, integrity check) don't run before this hour, Lagos
    # time, so nobody gets a reminder at 1 AM. Jobs that move money run on every tick, any hour.
    scheduler_daily_hour: int = 8
    # "Upcoming split" reminder: sent when the expected salary date is this many days away or fewer.
    reminder_days_ahead: int = 2

    # --- Observability ---
    sentry_dsn: SecretStr | None = None

    @field_validator(
        "public_base_url",
        "render_external_url",
        "database_url",
        "database_url_pooled",
        "jwt_secret_key",
        "client_ip_header",
        "paystack_secret_key",
        "paystack_public_key",
        "flutterwave_secret_key",
        "flutterwave_public_key",
        "flutterwave_encryption_key",
        "flutterwave_secret_hash",
        "sandbox_test_nin",
        "fixie_url",
        "flutterwave_v4_client_id",
        "flutterwave_v4_client_secret",
        "flutterwave_v4_encryption_key",
        "flutterwave_v4_secret_hash",
        "didit_api_key",
        "didit_workflow_id",
        "didit_webhook_secret",
        "kyc_callback_url",
        "brevo_api_key",
        "brevo_sender_email",
        "sentry_dsn",
        "scheduler_token",
        mode="before",
    )
    @classmethod
    def _blank_means_unset(cls, value: object) -> object:
        # Render and .env files often hold `NAME=` with nothing after it. Treat that as "not set",
        # so an empty webhook secret means "not configured" (503) instead of an empty secret.
        if isinstance(value, str) and value.strip() == "":
            return None
        return value

    @model_validator(mode="after")
    def _require_production_secrets(self) -> "Settings":
        # Fail at start-up, not on the first sign-in, if production is missing its signing key.
        key = self.jwt_secret_key.get_secret_value() if self.jwt_secret_key else ""
        if self.environment == "production" and len(key) < 32:
            raise ValueError("JWT_SECRET_KEY must be set in production (at least 32 characters).")
        if not key:
            # Local/test only: a random key per process. Tokens stop working on restart, which is fine here.
            self.jwt_secret_key = SecretStr(secrets.token_urlsafe(64))
        return self

    @property
    def base_url(self) -> str:
        """The API's public URL without a trailing slash (for links in emails)."""
        return (self.public_base_url or self.render_external_url or "http://localhost:8000").rstrip("/")


@lru_cache
def get_settings() -> Settings:
    """Read settings once and reuse them (environment variables don't change at runtime)."""
    return Settings()
