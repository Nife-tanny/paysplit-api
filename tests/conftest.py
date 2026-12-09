"""Shared test setup.

Tests never use real keys: we force ENVIRONMENT=test and blank out provider
keys so no test can accidentally call a real provider.
"""

import os

import pytest
from fastapi.testclient import TestClient

os.environ["ENVIRONMENT"] = "test"
for _name in ("SENTRY_DSN", "PAYSTACK_SECRET_KEY", "DIDIT_WEBHOOK_SECRET"):
    os.environ.pop(_name, None)


@pytest.fixture
def client() -> TestClient:
    from app.main import create_app

    return TestClient(create_app())
