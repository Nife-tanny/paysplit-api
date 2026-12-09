"""Application settings, loaded from environment variables.

Why pydantic-settings: every setting is typed and validated at start-up, so a
missing or malformed value fails fast instead of breaking a request later.

Secrets use SecretStr: printing or logging the settings object shows
'**********' instead of the real value. You must call .get_secret_value()
on purpose to read one, which makes accidental leaks much harder.
"""

from functools import lru_cache
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- General ---
    app_name: str = "PaySplit API"
    environment: Literal["local", "test", "production"] = "local"
    log_level: str = "INFO"
    # Scheduling and "expected salary date" are always computed in Lagos time.
    timezone: str = "Africa/Lagos"

    # --- Database (used from stage 1) ---
    database_url: SecretStr | None = None
    database_url_pooled: SecretStr | None = None

    # --- Paystack (test mode) ---
    paystack_secret_key: SecretStr | None = None
    paystack_public_key: SecretStr | None = None

    # --- Flutterwave (test mode): salary virtual accounts and payouts ---
    flutterwave_secret_key: SecretStr | None = None
    flutterwave_public_key: SecretStr | None = None
    flutterwave_encryption_key: SecretStr | None = None

    # Which provider answers "whose account is this?" for beneficiaries (FR-12).
    # Paystack for now: Flutterwave's test-mode lookup returns 503 (see docs/decisions.md).
    account_lookup_provider: Literal["paystack", "flutterwave"] = "paystack"

    # --- Didit (KYC sandbox) ---
    didit_api_key: SecretStr | None = None
    didit_workflow_id: str | None = None
    didit_webhook_secret: SecretStr | None = None

    # --- Brevo (transactional email over HTTPS; SMTP ports are blocked on Render free) ---
    brevo_api_key: SecretStr | None = None
    brevo_sender_email: str | None = None

    # --- Observability ---
    sentry_dsn: SecretStr | None = None


@lru_cache
def get_settings() -> Settings:
    """Read settings once and reuse them (environment variables don't change at runtime)."""
    return Settings()
