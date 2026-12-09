"""Small helpers shared by the auth tests."""

import re

from fastapi.testclient import TestClient

from app.providers.email import InMemoryEmailSender

PASSWORD = "Correct1Horse"
NEW_PASSWORD = "Battery9Staple"


def signup_body(email: str = "ada@example.com", password: str = PASSWORD, **overrides: str) -> dict[str, str]:
    body = {
        "first_name": "Ada",
        "last_name": "Obi",
        "email": email,
        "password": password,
        "confirm_password": password,
    }
    body.update(overrides)
    return body


def last_email(outbox: InMemoryEmailSender, template: str):  # noqa: ANN201
    matches = [m for m in outbox.outbox if m.template == template]
    assert matches, f"no {template} email was sent"
    return matches[-1]


def verification_token(outbox: InMemoryEmailSender) -> str:
    match = re.search(r"token=([A-Za-z0-9_\-]+)", last_email(outbox, "email_verification").text)
    assert match
    return match.group(1)


def reset_token(outbox: InMemoryEmailSender) -> str:
    match = re.search(r"reset code is:\s+([A-Za-z0-9_\-]+)", last_email(outbox, "password_reset").text)
    assert match
    return match.group(1)


def create_verified_user(client: TestClient, outbox: InMemoryEmailSender, email: str = "ada@example.com") -> None:
    assert client.post("/v1/auth/signup", json=signup_body(email)).status_code == 202
    assert client.post("/v1/auth/verify-email", json={"token": verification_token(outbox)}).status_code == 200


def login(client: TestClient, email: str = "ada@example.com", password: str = PASSWORD) -> dict:
    response = client.post("/v1/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200, response.text
    return response.json()


def bearer(tokens: dict) -> dict[str, str]:
    return {"Authorization": f"Bearer {tokens['access_token']}"}


def new_user(db, email: str = "ada@example.com"):  # noqa: ANN001, ANN201
    """A verified user inserted straight into the database (for ledger tests that don't need HTTP)."""
    from app.db.base import utcnow
    from app.models import User

    user = User(email=email, first_name="Ada", last_name="Obi", password_hash="x", email_verified_at=utcnow())
    db.add(user)
    db.commit()
    return user


def signed_in_user(client: TestClient, outbox: InMemoryEmailSender, email: str = "ada@example.com") -> dict[str, str]:
    """Sign up, verify and sign in through the API. Returns the Authorization header."""
    create_verified_user(client, outbox, email)
    return bearer(login(client, email))
