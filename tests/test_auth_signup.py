"""FR-01: sign up and email verification."""

import threading
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.db.base import utcnow
from app.db.session import get_sessionmaker
from app.models import AuditLog, OneTimeToken, User
from app.providers.email import InMemoryEmailSender
from app.services import auth
from app.services.audit import RequestContext
from tests.helpers import PASSWORD, last_email, signup_body, verification_token


def test_signup_creates_unverified_user_and_sends_verification_email(
    api: TestClient, db: Session, outbox: InMemoryEmailSender
) -> None:
    response = api.post("/v1/auth/signup", json=signup_body("Ada@Example.com"))
    assert response.status_code == 202
    user = db.scalar(select(User))
    assert user is not None
    assert user.email == "ada@example.com"  # stored lower-case
    assert user.email_verified_at is None
    assert user.password_hash.startswith("$argon2id$")  # hashed, never the plain password
    assert PASSWORD not in user.password_hash
    email = last_email(outbox, "email_verification")
    assert email.to_email == "ada@example.com"
    assert "/v1/auth/verify-email?token=" in email.text


def test_verification_token_is_stored_only_as_a_hash(api: TestClient, db: Session, outbox: InMemoryEmailSender) -> None:
    api.post("/v1/auth/signup", json=signup_body())
    token = verification_token(outbox)
    stored = db.scalar(select(OneTimeToken))
    assert stored is not None
    assert stored.token_hash != token and len(stored.token_hash) == 64


def test_signup_validation_errors(api: TestClient, db: Session) -> None:
    cases = [
        signup_body(confirm_password="Different1Pass"),  # mismatch
        signup_body(password="short1A", confirm_password="short1A"),  # too short
        signup_body(password="alllowercase1", confirm_password="alllowercase1"),  # no uppercase
        signup_body(password="NoNumbersHere", confirm_password="NoNumbersHere"),  # no digit
        signup_body(email="not-an-email"),
        signup_body(first_name="   "),
        {"email": "a@example.com"},  # missing fields
        {**signup_body(), "is_admin": True},  # unknown field
    ]
    for body in cases:
        response = api.post("/v1/auth/signup", json=body)
        assert response.status_code == 422, body
        assert response.json()["error"]["code"] == "validation_error"
        # The submitted password is never echoed back in the error.
        assert str(body.get("password", "@@none@@")) not in response.text
    assert db.scalar(select(func.count()).select_from(User)) == 0


def test_duplicate_signup_gives_same_answer_and_creates_no_second_account(
    api: TestClient, db: Session, outbox: InMemoryEmailSender
) -> None:
    first = api.post("/v1/auth/signup", json=signup_body())
    api.post("/v1/auth/verify-email", json={"token": verification_token(outbox)})
    second = api.post("/v1/auth/signup", json=signup_body("ADA@example.com", first_name="Mallory"))
    assert second.status_code == first.status_code == 202
    assert second.json() == first.json()  # can't be used to discover who has an account
    assert db.scalar(select(func.count()).select_from(User)) == 1
    assert db.scalar(select(User.first_name)) == "Ada"  # existing account untouched
    assert last_email(outbox, "account_exists").to_email == "ada@example.com"


def test_concurrent_duplicate_signups_create_exactly_one_user(db: Session) -> None:
    """Five sign-ups with the same email at the same moment: the unique index lets only one in."""
    barrier = threading.Barrier(5)
    errors: list[Exception] = []

    def attempt() -> None:
        with get_sessionmaker()() as session:
            barrier.wait()
            try:
                auth.sign_up(
                    session,
                    RequestContext(),
                    email="race@example.com",
                    password=PASSWORD,
                    first_name="R",
                    last_name="C",
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

    threads = [threading.Thread(target=attempt) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert db.scalar(select(func.count()).select_from(User).where(User.email == "race@example.com")) == 1


def test_verify_email_with_valid_token(api: TestClient, db: Session, outbox: InMemoryEmailSender) -> None:
    api.post("/v1/auth/signup", json=signup_body())
    response = api.post("/v1/auth/verify-email", json={"token": verification_token(outbox)})
    assert response.status_code == 200
    assert db.scalar(select(User.email_verified_at)) is not None


def test_verify_email_link_works_with_get(api: TestClient, db: Session, outbox: InMemoryEmailSender) -> None:
    api.post("/v1/auth/signup", json=signup_body())
    response = api.get("/v1/auth/verify-email", params={"token": verification_token(outbox)})
    assert response.status_code == 200
    assert db.scalar(select(User.email_verified_at)) is not None


def test_opening_the_same_link_twice_is_a_harmless_success(
    api: TestClient, db: Session, outbox: InMemoryEmailSender
) -> None:
    # e.g. a browser (or an email scanner) opened the link, then the person pasted the same token.
    api.post("/v1/auth/signup", json=signup_body())
    token = verification_token(outbox)
    assert api.get("/v1/auth/verify-email", params={"token": token}).status_code == 200
    first_verified_at = db.scalar(select(User.email_verified_at))
    db.rollback()
    again = api.post("/v1/auth/verify-email", json={"token": token})
    assert again.status_code == 200
    assert db.scalar(select(User.email_verified_at)) == first_verified_at  # nothing changed
    audits = db.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == "user.email_verified"))
    assert audits == 1


def test_verification_email_also_shows_the_code_as_plain_text(api: TestClient, outbox: InMemoryEmailSender) -> None:
    # Click tracking rewrites links, never plain text, so the code always survives.
    api.post("/v1/auth/signup", json=signup_body())
    token = verification_token(outbox)
    message = outbox.outbox[-1]
    assert f"\n{token}\n" in message.text and token in message.html


def test_invalid_or_expired_verification_token_does_not_verify(
    api: TestClient, db: Session, outbox: InMemoryEmailSender
) -> None:
    api.post("/v1/auth/signup", json=signup_body())
    assert api.post("/v1/auth/verify-email", json={"token": "x" * 43}).status_code == 400
    db.execute(update(OneTimeToken).values(expires_at=utcnow() - timedelta(seconds=1)))
    db.commit()
    assert api.post("/v1/auth/verify-email", json={"token": verification_token(outbox)}).status_code == 400
    db.expire_all()
    assert db.scalar(select(User.email_verified_at)) is None


def test_unverified_user_cannot_sign_in(api: TestClient) -> None:
    api.post("/v1/auth/signup", json=signup_body())
    response = api.post("/v1/auth/login", json={"email": "ada@example.com", "password": PASSWORD})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "email_not_verified"


def test_resend_verification_is_limited_per_account(api: TestClient, outbox: InMemoryEmailSender) -> None:
    api.post("/v1/auth/signup", json=signup_body())  # email 1
    for _ in range(4):
        assert api.post("/v1/auth/resend-verification", json={"email": "ada@example.com"}).status_code == 202
    sent = [m for m in outbox.outbox if m.template == "email_verification"]
    assert len(sent) == auth.MAX_EMAILS_PER_ACCOUNT_PER_HOUR


def test_resend_verification_for_unknown_email_looks_the_same(api: TestClient, outbox: InMemoryEmailSender) -> None:
    api.post("/v1/auth/signup", json=signup_body())
    known = api.post("/v1/auth/resend-verification", json={"email": "ada@example.com"})
    unknown = api.post("/v1/auth/resend-verification", json={"email": "nobody@example.com"})
    assert known.status_code == unknown.status_code == 202
    assert known.json() == unknown.json()
    assert all(m.to_email != "nobody@example.com" for m in outbox.outbox)


def test_using_one_verification_link_kills_the_others(
    api: TestClient, db: Session, outbox: InMemoryEmailSender
) -> None:
    """Using any one link verifies the email and kills the other outstanding links."""
    api.post("/v1/auth/signup", json=signup_body())
    first = verification_token(outbox)
    api.post("/v1/auth/resend-verification", json={"email": "ada@example.com"})
    second = verification_token(outbox)
    assert first != second
    assert api.post("/v1/auth/verify-email", json={"token": second}).status_code == 200
    assert api.post("/v1/auth/verify-email", json={"token": first}).status_code == 400
