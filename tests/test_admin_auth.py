"""FR-29: admin authentication, kept separate from customer accounts."""

import os
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Admin, AuditLog
from app.providers.email import InMemoryEmailSender
from app.services import auth
from tests.helpers import NEW_PASSWORD, PASSWORD, bearer, create_verified_user, login, reset_token

ADMIN_EMAIL = "ops@example.com"


@pytest.fixture
def admin(db: Session) -> Admin:
    return auth.create_admin(db, email=ADMIN_EMAIL, password=PASSWORD, first_name="Ops", last_name="Admin")


def admin_login(client: TestClient, email: str = ADMIN_EMAIL, password: str = PASSWORD) -> dict:
    response = client.post("/v1/admin/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200, response.text
    return response.json()


def test_admin_can_sign_in_and_read_own_profile(api: TestClient, admin: Admin) -> None:
    tokens = admin_login(api)
    me = api.get("/v1/admin/me", headers=bearer(tokens))
    assert me.status_code == 200
    assert me.json()["email"] == ADMIN_EMAIL


def test_there_is_no_public_way_to_create_an_admin(api: TestClient) -> None:
    paths = api.get("/openapi.json").json()["paths"]
    admin_paths = [p for p in paths if p.startswith("/v1/admin")]
    assert not any("signup" in p or "register" in p for p in admin_paths)
    # The customer sign-up can't be abused to create one either (unknown fields are rejected).
    body = {
        "first_name": "M",
        "last_name": "X",
        "email": "m@example.com",
        "password": PASSWORD,
        "confirm_password": PASSWORD,
        "role": "admin",
    }
    assert api.post("/v1/auth/signup", json=body).status_code == 422


def test_customer_token_is_refused_on_admin_endpoints(api: TestClient, outbox: InMemoryEmailSender) -> None:
    create_verified_user(api, outbox)
    user_tokens = login(api)
    response = api.get("/v1/admin/me", headers=bearer(user_tokens))
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "forbidden"


def test_admin_token_is_refused_on_customer_endpoints(api: TestClient, admin: Admin) -> None:
    tokens = admin_login(api)
    assert api.get("/v1/me", headers=bearer(tokens)).status_code == 403


def test_customer_credentials_do_not_work_on_admin_login(api: TestClient, outbox: InMemoryEmailSender) -> None:
    create_verified_user(api, outbox)
    response = api.post("/v1/admin/auth/login", json={"email": "ada@example.com", "password": PASSWORD})
    assert response.status_code == 401


def test_admin_refresh_token_does_not_work_on_customer_refresh(api: TestClient, admin: Admin) -> None:
    tokens = admin_login(api)
    assert api.post("/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}).status_code == 401
    assert api.post("/v1/admin/auth/refresh", json={"refresh_token": tokens["refresh_token"]}).status_code == 200


def test_admin_logout(api: TestClient, admin: Admin) -> None:
    tokens = admin_login(api)
    assert api.post("/v1/admin/auth/logout", headers=bearer(tokens)).status_code == 204
    assert api.get("/v1/admin/me", headers=bearer(tokens)).status_code == 401


def test_admin_password_reset(api: TestClient, admin: Admin, outbox: InMemoryEmailSender) -> None:
    assert api.post("/v1/admin/auth/password/forgot", json={"email": ADMIN_EMAIL}).status_code == 202
    token = reset_token(outbox)
    # An admin reset code can't be redeemed on the customer endpoint.
    body = {"token": token, "new_password": NEW_PASSWORD, "confirm_password": NEW_PASSWORD}
    assert api.post("/v1/auth/password/reset", json=body).status_code == 400
    # A fresh code works on the admin endpoint.
    api.post("/v1/admin/auth/password/forgot", json={"email": ADMIN_EMAIL})
    body["token"] = reset_token(outbox)
    assert api.post("/v1/admin/auth/password/reset", json=body).status_code == 200
    admin_login(api, password=NEW_PASSWORD)


def test_admin_logins_are_audited(api: TestClient, db: Session, admin: Admin) -> None:
    admin_login(api)
    api.post("/v1/admin/auth/login", json={"email": ADMIN_EMAIL, "password": "Wrong1Password"})
    actions = list(db.scalars(select(AuditLog.action).order_by(AuditLog.created_at)))
    assert actions == ["admin.created", "admin.login_succeeded", "admin.login_failed"]


def test_create_admin_cli(db: Session) -> None:
    env = {**os.environ, "ADMIN_PASSWORD": PASSWORD}
    cmd = [
        sys.executable,
        "scripts/create_admin.py",
        "--email",
        "Cli@Example.com",
        "--first-name",
        "C",
        "--last-name",
        "L",
    ]
    result = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)  # noqa: S603
    assert result.returncode == 0, result.stderr
    assert PASSWORD not in result.stdout + result.stderr
    assert db.scalar(select(Admin.email)) == "cli@example.com"

    again = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)  # noqa: S603
    assert again.returncode != 0 and "already exists" in again.stderr

    weak = subprocess.run(  # noqa: S603
        [*cmd[:3], "weak@example.com", *cmd[4:]], env={**env, "ADMIN_PASSWORD": "weak"}, capture_output=True, text=True
    )
    assert weak.returncode != 0

    bad_email = subprocess.run(  # noqa: S603
        [*cmd[:3], "ops@paysplit.test", *cmd[4:]], env=env, capture_output=True, text=True
    )
    assert bad_email.returncode != 0 and "Invalid email" in bad_email.stderr
