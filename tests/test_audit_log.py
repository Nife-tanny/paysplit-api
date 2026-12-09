"""The audit log records sensitive actions and can't be rewritten."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.models import AuditLog
from app.providers.email import InMemoryEmailSender
from tests.helpers import PASSWORD, bearer, create_verified_user, login


def test_auth_actions_are_audited_without_personal_data(
    api: TestClient, db: Session, outbox: InMemoryEmailSender
) -> None:
    create_verified_user(api, outbox)
    tokens = login(api)
    api.post("/v1/auth/login", json={"email": "ada@example.com", "password": "Wrong1Password"})
    api.post("/v1/auth/logout", headers=bearer(tokens))

    rows = list(db.scalars(select(AuditLog).order_by(AuditLog.created_at)))
    assert [r.action for r in rows] == [
        "user.signed_up",
        "user.email_verified",
        "user.login_succeeded",
        "user.login_failed",
        "user.session_revoked",
    ]
    assert all(r.request_id for r in rows)  # every entry links to the request's log lines
    flat = " ".join(f"{r.details} {r.ip_address}" for r in rows)
    assert "ada@example.com" not in flat and PASSWORD not in flat


def test_audit_rows_cannot_be_updated(api: TestClient, db: Session, outbox: InMemoryEmailSender) -> None:
    create_verified_user(api, outbox)
    with pytest.raises(DBAPIError, match="append-only"):
        db.execute(update(AuditLog).values(action="tampered"))
    db.rollback()


def test_audit_rows_cannot_be_deleted(api: TestClient, db: Session, outbox: InMemoryEmailSender) -> None:
    create_verified_user(api, outbox)
    with pytest.raises(DBAPIError, match="append-only"):
        db.execute(delete(AuditLog))
    db.rollback()
