"""Shared test setup.

Tests never use real keys or real databases:
- ENVIRONMENT=test, provider keys are removed, and emails go to an in-memory
  outbox instead of Brevo.
- Database tests use TEST_DATABASE_URL only (never DATABASE_URL), and refuse to
  run unless the database name contains "test", because every test empties the
  tables. Point it at a local Postgres or a throwaway Neon branch, never at the
  real database.

Without TEST_DATABASE_URL, database tests are SKIPPED locally (with a message)
and FAIL in CI, so CI can never go green without actually running them.
"""

import os
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlsplit

import pytest

os.environ["ENVIRONMENT"] = "test"  # also makes Settings ignore .env (see app/core/config.py)
for _name in ("SENTRY_DSN", "PAYSTACK_SECRET_KEY", "DIDIT_WEBHOOK_SECRET", "BREVO_API_KEY", "JWT_SECRET_KEY"):
    os.environ.pop(_name, None)


def _test_database_url() -> str | None:
    """TEST_DATABASE_URL from the environment, or else from the TEST_DATABASE_URL line in .env (and nothing else)."""
    if os.environ.get("TEST_DATABASE_URL"):
        return os.environ["TEST_DATABASE_URL"]
    env_file = Path(__file__).resolve().parent.parent / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("TEST_DATABASE_URL="):
                return line.split("=", 1)[1].strip() or None
    return None


TEST_DATABASE_URL = _test_database_url()
if TEST_DATABASE_URL:
    os.environ["DATABASE_URL"] = TEST_DATABASE_URL
    os.environ["DATABASE_URL_POOLED"] = TEST_DATABASE_URL
else:
    # Never fall back to the real database.
    os.environ.pop("DATABASE_URL", None)
    os.environ.pop("DATABASE_URL_POOLED", None)

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.core.rate_limit import limiter  # noqa: E402
from app.providers.email import InMemoryEmailSender  # noqa: E402
from app.providers.registry import get_email_sender  # noqa: E402

TABLES = [
    "notification_preferences",
    "notifications",
    "scheduler_runs",
    "payout_attempts",
    "payouts",
    "split_allocations",
    "split_executions",
    "split_rules",
    "beneficiaries",
    "resolved_account_names",
    "webhook_events",
    "kyc_verifications",
    "ledger_entries",
    "ledger_transactions",
    "ledger_accounts",
    "wallets",
    "audit_logs",
    "auth_sessions",
    "one_time_tokens",
    "users",
    "admins",
]


@pytest.fixture
def outbox() -> InMemoryEmailSender:
    """Every email the app 'sends' during a test lands here."""
    return InMemoryEmailSender()


@pytest.fixture
def client(outbox: InMemoryEmailSender) -> TestClient:
    from app.main import create_app

    app = create_app()
    app.dependency_overrides[get_email_sender] = lambda: outbox
    limiter.reset()  # rate-limit counters must not leak from one test into the next
    return TestClient(app)


@pytest.fixture(scope="session")
def migrated_database() -> None:
    """Runs ALL migrations once (down to empty, then up to head), which also tests them."""
    if not TEST_DATABASE_URL:
        message = "TEST_DATABASE_URL is not set (see README: Tests)."
        if os.environ.get("CI"):
            pytest.fail(message)
        pytest.skip(message)
    db_name = urlsplit(TEST_DATABASE_URL).path.lstrip("/")
    if "test" not in db_name:
        pytest.exit(f"Refusing to run: database name '{db_name}' must contain 'test'.", returncode=2)

    from alembic import command
    from alembic.config import Config

    config = Config("alembic.ini")
    command.downgrade(config, "base")
    command.upgrade(config, "head")


@pytest.fixture
def db(migrated_database: None) -> Iterator[Session]:
    """A clean database for each test, plus a session to inspect it."""
    from app.db.session import get_sessionmaker

    session = get_sessionmaker()()
    session.execute(text(f"TRUNCATE {', '.join(TABLES)} RESTART IDENTITY CASCADE"))
    session.commit()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def api(client: TestClient, db: Session) -> TestClient:
    """A test client backed by a clean database."""
    return client


# Profile/KYC fixtures (fake verification provider, Didit webhook secret), shared by several files.
from tests.kyc_helpers import didit_webhooks, fake_kyc  # noqa: E402, F401
from tests.stage4_helpers import providers  # noqa: E402, F401
