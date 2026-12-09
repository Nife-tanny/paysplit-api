"""Sign in, account lockout, rate limiting and token checks on protected endpoints."""

from datetime import UTC, datetime, timedelta

import jwt
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.security import ISSUER, Audience
from app.models import AuditLog, User
from app.providers.email import InMemoryEmailSender
from tests.helpers import PASSWORD, bearer, create_verified_user, login


def test_login_returns_tokens_and_me_works(api: TestClient, outbox: InMemoryEmailSender) -> None:
    create_verified_user(api, outbox)
    tokens = login(api)
    assert tokens["token_type"] == "bearer"
    assert tokens["expires_in"] == 15 * 60
    me = api.get("/v1/me", headers=bearer(tokens))
    assert me.status_code == 200
    assert me.json()["email"] == "ada@example.com"
    assert me.json()["email_verified"] is True
    assert "password_hash" not in me.text


def test_login_email_is_case_insensitive(api: TestClient, outbox: InMemoryEmailSender) -> None:
    create_verified_user(api, outbox)
    login(api, email="ADA@Example.COM")


def test_wrong_password_and_unknown_email_get_the_same_answer(api: TestClient, outbox: InMemoryEmailSender) -> None:
    create_verified_user(api, outbox)
    wrong = api.post("/v1/auth/login", json={"email": "ada@example.com", "password": "Wrong1Password"})
    unknown = api.post("/v1/auth/login", json={"email": "ghost@example.com", "password": "Wrong1Password"})
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json()["error"]["code"] == unknown.json()["error"]["code"] == "invalid_credentials"
    assert wrong.json()["error"]["message"] == unknown.json()["error"]["message"]


def test_account_locks_after_too_many_wrong_passwords(
    api: TestClient, db: Session, outbox: InMemoryEmailSender
) -> None:
    create_verified_user(api, outbox)
    for _ in range(get_settings().max_failed_logins):
        api.post("/v1/auth/login", json={"email": "ada@example.com", "password": "Wrong1Password"})
    # Even the RIGHT password is refused while locked.
    locked = api.post("/v1/auth/login", json={"email": "ada@example.com", "password": PASSWORD})
    assert locked.status_code == 429
    assert locked.json()["error"]["code"] == "account_locked"
    assert "Retry-After" in locked.headers
    actions = set(db.scalars(select(AuditLog.action)))
    assert {"user.login_failed", "user.account_locked"} <= actions


def test_lock_expires(api: TestClient, db: Session, outbox: InMemoryEmailSender) -> None:
    create_verified_user(api, outbox)
    user = db.scalar(select(User))
    assert user is not None
    user.locked_until = datetime.now(UTC) - timedelta(seconds=1)
    db.commit()
    login(api)


def test_successful_login_resets_failed_count(api: TestClient, db: Session, outbox: InMemoryEmailSender) -> None:
    create_verified_user(api, outbox)
    for _ in range(get_settings().max_failed_logins - 1):
        api.post("/v1/auth/login", json={"email": "ada@example.com", "password": "Wrong1Password"})
    login(api)
    db.expire_all()
    assert db.scalar(select(User.failed_login_count)) == 0


def test_login_is_rate_limited_per_ip(api: TestClient) -> None:
    responses = [
        api.post("/v1/auth/login", json={"email": f"u{i}@example.com", "password": "Whatever1"}) for i in range(11)
    ]
    assert [r.status_code for r in responses[:10]] == [401] * 10
    assert responses[10].status_code == 429
    assert responses[10].json()["error"]["code"] == "rate_limited"
    assert int(responses[10].headers["Retry-After"]) > 0


def test_disabled_account_cannot_sign_in(api: TestClient, db: Session, outbox: InMemoryEmailSender) -> None:
    create_verified_user(api, outbox)
    tokens = login(api)
    user = db.scalar(select(User))
    assert user is not None
    user.is_active = False
    db.commit()
    assert api.post("/v1/auth/login", json={"email": "ada@example.com", "password": PASSWORD}).status_code == 403
    # Existing tokens stop working too.
    assert api.get("/v1/me", headers=bearer(tokens)).status_code == 401


# ---- protected endpoints reject bad tokens


def _token(secret: str, **overrides: object) -> str:
    now = datetime.now(UTC)
    claims: dict[str, object] = {
        "iss": ISSUER,
        "aud": Audience.USER.value,
        "sub": "00000000-0000-0000-0000-000000000001",
        "sid": "00000000-0000-0000-0000-000000000002",
        "typ": "access",
        "iat": now,
        "exp": now + timedelta(minutes=5),
    }
    claims.update(overrides)
    return jwt.encode(claims, secret, algorithm="HS256")


def test_protected_endpoint_requires_a_token(api: TestClient) -> None:
    response = api.get("/v1/me")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_garbage_tampered_expired_and_forged_tokens_are_rejected(api: TestClient, outbox: InMemoryEmailSender) -> None:
    create_verified_user(api, outbox)
    real = login(api)["access_token"]
    secret = get_settings().jwt_secret_key.get_secret_value()  # type: ignore[union-attr]
    header, payload, signature = real.split(".")
    tampered = f"{header}.{payload}.{signature[:-4]}AAAA"
    expired = _token(secret, exp=datetime.now(UTC) - timedelta(seconds=10))
    forged = _token("not-the-real-secret-but-long-enough-for-hs256")
    alg_none = jwt.encode({"sub": "x", "aud": Audience.USER.value, "iss": ISSUER}, key=None, algorithm="none")
    unknown_session = _token(secret)  # signed correctly, but the session doesn't exist
    for bad in ["garbage", tampered, expired, forged, alg_none, unknown_session]:
        response = api.get("/v1/me", headers={"Authorization": f"Bearer {bad}"})
        assert response.status_code == 401, bad


def test_refresh_token_is_not_accepted_as_access_token(api: TestClient, outbox: InMemoryEmailSender) -> None:
    create_verified_user(api, outbox)
    tokens = login(api)
    response = api.get("/v1/me", headers={"Authorization": f"Bearer {tokens['refresh_token']}"})
    assert response.status_code == 401
