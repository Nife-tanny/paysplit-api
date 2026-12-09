"""KYC endpoints (FR-04, FR-05): start/resume, status, refresh, attempts, access control.

The provider is the FakeVerificationProvider (tests/kyc_helpers.py), which
behaves like Didit: the same unfinished session comes back for the same user.
"""

import threading

from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import AuditLog, KycVerification, User
from app.providers.email import InMemoryEmailSender
from app.providers.types import KycSessionState
from tests.helpers import signed_in_user
from tests.kyc_helpers import FakeVerificationProvider, complete_profile


def ready_user(api: TestClient, outbox: InMemoryEmailSender, email: str = "ada@example.com") -> dict[str, str]:
    headers = signed_in_user(api, outbox, email)
    complete_profile(api, headers)
    return headers


def set_state(db: Session, state: KycSessionState) -> None:
    """Move the newest verification to `state` the way a provider result would (through the service)."""
    from app.services import kyc
    from app.services.audit import SYSTEM_CONTEXT

    verification = db.scalars(select(KycVerification).order_by(KycVerification.created_at.desc())).first()
    locked = kyc._lock_verification(db, verification.id)
    kyc.apply_result(
        db, SYSTEM_CONTEXT, locked, new_state=state, provider_status=state.value, occurred_at=None, source="test"
    )
    db.commit()


def test_start_requires_a_complete_profile(
    api: TestClient, outbox: InMemoryEmailSender, fake_kyc: FakeVerificationProvider
) -> None:
    headers = signed_in_user(api, outbox)
    response = api.post("/v1/kyc/sessions", headers=headers)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "profile_incomplete"
    assert fake_kyc.start_calls == []  # the provider (and its fees) is never reached


def test_start_returns_the_hosted_link_and_moves_status_to_in_progress(
    api: TestClient, outbox: InMemoryEmailSender, db: Session, fake_kyc: FakeVerificationProvider
) -> None:
    headers = ready_user(api, outbox)
    response = api.post("/v1/kyc/sessions", json={"id_type": "bvn"}, headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["hosted_url"].startswith("https://verify.example.test/session/")
    assert body["kyc_status"] == "in_progress"
    assert body["resumed"] is False

    user = db.scalars(select(User)).one()
    assert fake_kyc.start_calls == [{"user": str(user.id), "country": "NG", "id_type": "bvn"}]
    verification = db.scalars(select(KycVerification)).one()
    assert (verification.state, verification.requested_id_type) == ("open", "bvn")
    audit = db.scalars(select(AuditLog).where(AuditLog.action == "kyc.session_started")).one()
    assert audit.details["user_status_to"] == "in_progress"

    me = api.get("/v1/me", headers=headers).json()
    assert me["kyc_status"] == "in_progress"
    assert me["onboarding"]["steps"][2] == {"step": "identity_verification", "done": False}


def test_starting_again_resumes_the_unfinished_session(
    api: TestClient, outbox: InMemoryEmailSender, db: Session, fake_kyc: FakeVerificationProvider
) -> None:
    headers = ready_user(api, outbox)
    first = api.post("/v1/kyc/sessions", headers=headers).json()
    second = api.post("/v1/kyc/sessions", headers=headers).json()
    assert second["resumed"] is True
    assert second["verification_id"] == first["verification_id"]
    assert second["hosted_url"] == first["hosted_url"]
    assert len(fake_kyc.start_calls) == 1  # resumed from our own record, no second provider call
    assert db.scalar(select(func.count()).select_from(KycVerification)) == 1


def test_a_closed_session_lets_the_user_start_a_new_attempt(
    api: TestClient, outbox: InMemoryEmailSender, db: Session, fake_kyc: FakeVerificationProvider
) -> None:
    headers = ready_user(api, outbox)
    first = api.post("/v1/kyc/sessions", headers=headers).json()
    set_state(db, KycSessionState.CLOSED)  # the user abandoned it
    fake_kyc.close_session(str(db.scalars(select(User.id)).one()))
    status = api.get("/v1/kyc", headers=headers).json()
    assert status["kyc_status"] == "action_required"
    assert status["can_start_new"] is True and status["resume_url"] is None

    second = api.post("/v1/kyc/sessions", headers=headers).json()
    assert second["resumed"] is False and second["verification_id"] != first["verification_id"]
    assert second["kyc_status"] == "in_progress"
    assert api.get("/v1/kyc", headers=headers).json()["attempts_used"] == 2


def test_rejected_user_can_retry_until_attempts_run_out(
    api: TestClient, outbox: InMemoryEmailSender, db: Session, fake_kyc: FakeVerificationProvider
) -> None:
    headers = ready_user(api, outbox)
    user_id = str(db.scalars(select(User.id)).one())
    limit = get_settings().kyc_max_attempts
    for _ in range(limit):
        assert api.post("/v1/kyc/sessions", headers=headers).json()["resumed"] is False
        set_state(db, KycSessionState.REJECTED)
        fake_kyc.close_session(user_id)
    assert api.get("/v1/me", headers=headers).json()["kyc_status"] == "rejected"

    response = api.post("/v1/kyc/sessions", headers=headers)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "kyc_attempts_exhausted"
    assert response.json()["error"]["details"] == {"attempts_used": limit, "attempts_allowed": limit}
    assert len(fake_kyc.start_calls) == limit
    assert api.get("/v1/kyc", headers=headers).json()["can_start_new"] is False


def test_cannot_start_while_in_review_or_after_approval(
    api: TestClient, outbox: InMemoryEmailSender, db: Session, fake_kyc: FakeVerificationProvider
) -> None:
    headers = ready_user(api, outbox)
    api.post("/v1/kyc/sessions", headers=headers)
    set_state(db, KycSessionState.IN_REVIEW)
    response = api.post("/v1/kyc/sessions", headers=headers)
    assert (response.status_code, response.json()["error"]["code"]) == (409, "kyc_in_review")
    # FR-04: pending review is shown as pending, never as approved.
    status = api.get("/v1/kyc", headers=headers).json()
    assert (status["kyc_status"], status["current"]["check_status"]) == ("pending_review", "in_review")

    set_state(db, KycSessionState.APPROVED)
    response = api.post("/v1/kyc/sessions", headers=headers)
    assert (response.status_code, response.json()["error"]["code"]) == (409, "kyc_already_approved")
    me = api.get("/v1/me", headers=headers).json()
    assert me["kyc_status"] == "approved" and me["onboarding"]["complete"] is True
    assert me["onboarding"]["next_step"] is None


def test_provider_outage_answers_503_and_saves_nothing(
    api: TestClient, outbox: InMemoryEmailSender, db: Session, fake_kyc: FakeVerificationProvider
) -> None:
    headers = ready_user(api, outbox)
    fake_kyc.fail = True
    response = api.post("/v1/kyc/sessions", headers=headers)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "kyc_provider_unavailable"
    assert response.headers["retry-after"] == "60"
    assert db.scalar(select(func.count()).select_from(KycVerification)) == 0
    assert api.get("/v1/me", headers=headers).json()["kyc_status"] == "not_started"


def test_refresh_applies_the_providers_answer(
    api: TestClient, outbox: InMemoryEmailSender, db: Session, fake_kyc: FakeVerificationProvider
) -> None:
    headers = ready_user(api, outbox)
    assert api.post("/v1/kyc/refresh", headers=headers).json()["error"]["code"] == "kyc_not_started"

    api.post("/v1/kyc/sessions", headers=headers)
    session_id = db.scalars(select(KycVerification.provider_session_id)).one()
    unchanged = api.post("/v1/kyc/refresh", headers=headers).json()
    assert (unchanged["outcome"], unchanged["kyc_status"]) == ("unchanged", "in_progress")

    fake_kyc.next_result[session_id] = KycSessionState.APPROVED
    body = api.post("/v1/kyc/refresh", headers=headers).json()
    assert (body["outcome"], body["kyc_status"]) == ("applied", "approved")
    assert body["current"]["check_status"] == "approved" and body["current"]["decided_at"] is not None
    change = db.scalars(select(AuditLog).where(AuditLog.action == "kyc.status_changed")).one()
    assert change.details["source"] == "refresh" and change.details["user_status_to"] == "approved"

    fake_kyc.fail = True
    assert api.post("/v1/kyc/refresh", headers=headers).status_code == 503


def test_refresh_ignores_an_answer_for_a_different_user(
    api: TestClient, outbox: InMemoryEmailSender, db: Session, fake_kyc: FakeVerificationProvider
) -> None:
    headers = ready_user(api, outbox)
    api.post("/v1/kyc/sessions", headers=headers)
    session_id = db.scalars(select(KycVerification.provider_session_id)).one()
    fake_kyc.next_result[session_id] = KycSessionState.APPROVED
    fake_kyc.vendor_override = "someone-else"
    body = api.post("/v1/kyc/refresh", headers=headers).json()
    assert body["outcome"] == "ignored_user_mismatch" and body["kyc_status"] == "in_progress"


def test_users_only_see_their_own_verification(
    api: TestClient, outbox: InMemoryEmailSender, fake_kyc: FakeVerificationProvider
) -> None:
    ada = ready_user(api, outbox, "ada@example.com")
    ben = ready_user(api, outbox, "ben@example.com")
    ada_link = api.post("/v1/kyc/sessions", headers=ada).json()["hosted_url"]
    ben_view = api.get("/v1/kyc", headers=ben).json()
    assert ben_view["kyc_status"] == "not_started" and ben_view["history"] == []
    assert ada_link not in str(ben_view)
    ben_start = api.post("/v1/kyc/sessions", headers=ben).json()
    assert ben_start["hosted_url"] != ada_link


def test_kyc_endpoints_require_a_customer_token(api: TestClient, db: Session) -> None:
    from tests.test_admin_ledger import admin_headers

    for method, path in (("post", "/v1/kyc/sessions"), ("get", "/v1/kyc"), ("post", "/v1/kyc/refresh")):
        assert getattr(api, method)(path).status_code == 401
    admin = admin_headers(api, db)
    assert api.post("/v1/kyc/sessions", headers=admin).status_code == 403
    assert api.get("/v1/kyc", headers=admin).status_code == 403


def test_return_page_is_public_and_trusts_nothing_in_the_url(api: TestClient) -> None:
    response = api.get("/v1/kyc/return?verificationSessionId=abc&status=Approved")
    assert response.status_code == 200
    assert "close this page" in response.json()["message"]


def test_parallel_starts_record_exactly_one_session(
    api: TestClient, outbox: InMemoryEmailSender, db: Session, fake_kyc: FakeVerificationProvider
) -> None:
    """Five 'start' requests at the same moment (double-clicks, retries): one verification row."""
    headers = ready_user(api, outbox)
    barrier = threading.Barrier(5)
    codes: list[int] = []

    def start() -> None:
        barrier.wait()
        codes.append(api.post("/v1/kyc/sessions", headers=headers).status_code)

    threads = [threading.Thread(target=start) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert codes == [200] * 5
    assert db.scalar(select(func.count()).select_from(KycVerification)) == 1
    assert db.scalar(select(User.kyc_status)) == "in_progress"


def test_start_is_rate_limited(
    api: TestClient, outbox: InMemoryEmailSender, fake_kyc: FakeVerificationProvider
) -> None:
    headers = ready_user(api, outbox)
    codes = [api.post("/v1/kyc/sessions", headers=headers).status_code for _ in range(11)]
    assert codes[:10] == [200] * 10
    assert codes[10] == 429


def test_refresh_picks_up_a_lookup_decline_reason(
    api: TestClient, outbox: InMemoryEmailSender, db: Session, fake_kyc: FakeVerificationProvider
) -> None:
    from app.providers.types import KycDeclineReason

    headers = ready_user(api, outbox)
    api.post("/v1/kyc/sessions", headers=headers)
    session_id = db.scalars(select(KycVerification.provider_session_id)).one()
    fake_kyc.next_result[session_id] = KycSessionState.LOOKUP_FAILED
    fake_kyc.next_reason[session_id] = KycDeclineReason.DETAILS_MISMATCH
    body = api.post("/v1/kyc/refresh", headers=headers).json()
    assert (body["outcome"], body["kyc_status"]) == ("applied", "action_required")
    assert body["current"]["decline_reason"] == "details_mismatch"
