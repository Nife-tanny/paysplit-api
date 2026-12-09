"""Refresh-token rotation, reuse detection, sign-out and session management."""

import threading

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.db.session import get_sessionmaker
from app.models import AuditLog, AuthSession
from app.providers.email import InMemoryEmailSender
from app.services import auth
from app.services.audit import RequestContext
from app.services.auth import AccountKind
from tests.helpers import bearer, create_verified_user, login


def test_refresh_rotates_tokens(api: TestClient, outbox: InMemoryEmailSender) -> None:
    create_verified_user(api, outbox)
    first = login(api)
    response = api.post("/v1/auth/refresh", json={"refresh_token": first["refresh_token"]})
    assert response.status_code == 200
    second = response.json()
    assert second["refresh_token"] != first["refresh_token"]
    assert second["session_id"] == first["session_id"]
    assert api.get("/v1/me", headers=bearer(second)).status_code == 200


def test_reusing_an_old_refresh_token_revokes_the_session(
    api: TestClient, db: Session, outbox: InMemoryEmailSender
) -> None:
    create_verified_user(api, outbox)
    first = login(api)
    second = api.post("/v1/auth/refresh", json={"refresh_token": first["refresh_token"]}).json()

    # An attacker replays the OLD refresh token:
    replay = api.post("/v1/auth/refresh", json={"refresh_token": first["refresh_token"]})
    assert replay.status_code == 401

    # ...so the whole session is ended, including the legitimate user's newer tokens.
    assert api.post("/v1/auth/refresh", json={"refresh_token": second["refresh_token"]}).status_code == 401
    assert api.get("/v1/me", headers=bearer(second)).status_code == 401
    session = db.scalar(select(AuthSession))
    assert session is not None and session.revoked_reason == "refresh_token_reuse"
    assert db.scalar(select(AuditLog).where(AuditLog.action == "auth.refresh_token_reuse_detected")) is not None


def test_unknown_refresh_token_is_rejected(api: TestClient) -> None:
    assert api.post("/v1/auth/refresh", json={"refresh_token": "y" * 43}).status_code == 401


def test_concurrent_refreshes_with_the_same_token_succeed_at_most_once(
    api: TestClient, outbox: InMemoryEmailSender
) -> None:
    create_verified_user(api, outbox)
    refresh_token = login(api)["refresh_token"]
    barrier = threading.Barrier(5)
    results: list[str] = []

    def attempt() -> None:
        with get_sessionmaker()() as session:
            barrier.wait()
            try:
                auth.refresh_session(session, RequestContext(), AccountKind.USER, refresh_token)
                results.append("ok")
            except AppError:
                results.append("rejected")

    threads = [threading.Thread(target=attempt) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count("ok") == 1
    assert results.count("rejected") == 4


def test_logout_revokes_the_session_immediately(api: TestClient, outbox: InMemoryEmailSender) -> None:
    create_verified_user(api, outbox)
    tokens = login(api)
    assert api.post("/v1/auth/logout", headers=bearer(tokens)).status_code == 204
    # The access token hasn't expired yet, but the session is gone, so it no longer works.
    assert api.get("/v1/me", headers=bearer(tokens)).status_code == 401
    assert api.post("/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}).status_code == 401


def test_list_and_revoke_my_sessions(api: TestClient, outbox: InMemoryEmailSender) -> None:
    create_verified_user(api, outbox)
    laptop = login(api)
    phone = login(api)
    listed = api.get("/v1/auth/sessions", headers=bearer(laptop)).json()["data"]
    assert len(listed) == 2
    assert [s["current"] for s in listed if s["id"] == laptop["session_id"]] == [True]

    # Sign out the "lost phone" from the laptop.
    assert api.delete(f"/v1/auth/sessions/{phone['session_id']}", headers=bearer(laptop)).status_code == 204
    assert api.get("/v1/me", headers=bearer(phone)).status_code == 401
    assert api.get("/v1/me", headers=bearer(laptop)).status_code == 200


def test_user_cannot_see_or_revoke_another_users_session(api: TestClient, outbox: InMemoryEmailSender) -> None:
    create_verified_user(api, outbox, "ada@example.com")
    create_verified_user(api, outbox, "bola@example.com")
    ada = login(api, "ada@example.com")
    bola = login(api, "bola@example.com")

    ada_sessions = api.get("/v1/auth/sessions", headers=bearer(ada)).json()["data"]
    assert {s["id"] for s in ada_sessions} == {ada["session_id"]}

    response = api.delete(f"/v1/auth/sessions/{bola['session_id']}", headers=bearer(ada))
    assert response.status_code == 404  # not 403: don't confirm someone else's session exists
    assert api.get("/v1/me", headers=bearer(bola)).status_code == 200
