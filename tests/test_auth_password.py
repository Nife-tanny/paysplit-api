"""Forgot password, reset password and change password."""

from datetime import timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.db.base import utcnow
from app.models import AuthSession, OneTimeToken
from app.providers.email import InMemoryEmailSender
from tests.helpers import NEW_PASSWORD, PASSWORD, bearer, create_verified_user, last_email, login, reset_token


def _reset_body(token: str, password: str = NEW_PASSWORD) -> dict[str, str]:
    return {"token": token, "new_password": password, "confirm_password": password}


def test_forgot_password_answers_the_same_for_unknown_email(api: TestClient, outbox: InMemoryEmailSender) -> None:
    create_verified_user(api, outbox)
    known = api.post("/v1/auth/password/forgot", json={"email": "ada@example.com"})
    unknown = api.post("/v1/auth/password/forgot", json={"email": "ghost@example.com"})
    assert known.status_code == unknown.status_code == 202
    assert known.json() == unknown.json()
    assert last_email(outbox, "password_reset").to_email == "ada@example.com"
    assert all(m.to_email != "ghost@example.com" for m in outbox.outbox)


def test_reset_password_flow_signs_out_everywhere(api: TestClient, db: Session, outbox: InMemoryEmailSender) -> None:
    create_verified_user(api, outbox)
    old_tokens = login(api)
    api.post("/v1/auth/password/forgot", json={"email": "ada@example.com"})
    response = api.post("/v1/auth/password/reset", json=_reset_body(reset_token(outbox)))
    assert response.status_code == 200

    assert api.get("/v1/me", headers=bearer(old_tokens)).status_code == 401  # old session ended
    assert api.post("/v1/auth/login", json={"email": "ada@example.com", "password": PASSWORD}).status_code == 401
    login(api, password=NEW_PASSWORD)
    assert last_email(outbox, "password_changed").to_email == "ada@example.com"
    assert db.scalar(select(AuthSession.revoked_reason).where(AuthSession.id == old_tokens["session_id"])) == (
        "password_reset"
    )


def test_reset_token_works_once_and_expires(api: TestClient, db: Session, outbox: InMemoryEmailSender) -> None:
    create_verified_user(api, outbox)
    api.post("/v1/auth/password/forgot", json={"email": "ada@example.com"})
    token = reset_token(outbox)
    assert api.post("/v1/auth/password/reset", json=_reset_body(token)).status_code == 200
    assert api.post("/v1/auth/password/reset", json=_reset_body(token, "Another5Pass")).status_code == 400

    api.post("/v1/auth/password/forgot", json={"email": "ada@example.com"})
    db.execute(update(OneTimeToken).values(expires_at=utcnow() - timedelta(seconds=1)))
    db.commit()
    expired = api.post("/v1/auth/password/reset", json=_reset_body(reset_token(outbox), "Another5Pass"))
    assert expired.status_code == 400
    assert expired.json()["error"]["code"] == "invalid_token"


def test_verification_token_cannot_be_used_as_reset_token(api: TestClient, outbox: InMemoryEmailSender) -> None:
    from tests.helpers import signup_body, verification_token

    api.post("/v1/auth/signup", json=signup_body())
    response = api.post("/v1/auth/password/reset", json=_reset_body(verification_token(outbox)))
    assert response.status_code == 400


def test_reset_rejects_weak_password(api: TestClient, outbox: InMemoryEmailSender) -> None:
    create_verified_user(api, outbox)
    api.post("/v1/auth/password/forgot", json={"email": "ada@example.com"})
    assert api.post("/v1/auth/password/reset", json=_reset_body(reset_token(outbox), "weakpass")).status_code == 422


def test_change_password_needs_current_password_and_signs_out_other_sessions(
    api: TestClient, outbox: InMemoryEmailSender
) -> None:
    create_verified_user(api, outbox)
    here = login(api)
    elsewhere = login(api)
    wrong = api.post(
        "/v1/auth/password/change",
        headers=bearer(here),
        json={"current_password": "Wrong1Password", "new_password": NEW_PASSWORD, "confirm_password": NEW_PASSWORD},
    )
    assert wrong.status_code == 400
    assert wrong.json()["error"]["code"] == "wrong_current_password"

    ok = api.post(
        "/v1/auth/password/change",
        headers=bearer(here),
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD, "confirm_password": NEW_PASSWORD},
    )
    assert ok.status_code == 200
    assert api.get("/v1/me", headers=bearer(here)).status_code == 200  # this device stays signed in
    assert api.get("/v1/me", headers=bearer(elsewhere)).status_code == 401  # others are signed out
    login(api, password=NEW_PASSWORD)


def test_change_password_requires_sign_in(api: TestClient) -> None:
    response = api.post(
        "/v1/auth/password/change",
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD, "confirm_password": NEW_PASSWORD},
    )
    assert response.status_code == 401
