"""Didit webhooks end to end: signature -> de-duplication -> status rules -> eligibility.

Uses the REAL Didit adapter (with a fake secret) and the fake provider only to
create the session. Covers: duplicates (one after another and at the same time),
late and out-of-order events, decisions that must not revert, reviewer
overrides, approval expiry, unknown sessions, forged and replayed requests.
"""

import json
import threading
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import AuditLog, KycVerification, User, WebhookEventRecord
from app.providers.email import InMemoryEmailSender
from tests.helpers import signed_in_user
from tests.kyc_helpers import (
    FAKE_BVN,
    FakeVerificationProvider,
    complete_profile,
    didit_event,
    lookup_decision,
    send_didit,
)

pytestmark = pytest.mark.usefixtures("didit_webhooks")

T0 = int(time.time())  # "created_at": when the provider says the status changed (Unix seconds)


@pytest.fixture
def started(api: TestClient, outbox: InMemoryEmailSender, db: Session, fake_kyc: FakeVerificationProvider) -> dict:
    """A signed-in user with an open verification session. Returns ids and headers."""
    headers = signed_in_user(api, outbox)
    complete_profile(api, headers)
    assert api.post("/v1/kyc/sessions", headers=headers).status_code == 200
    verification = db.scalars(select(KycVerification)).one()
    return {"headers": headers, "session": verification.provider_session_id, "user": str(verification.user_id)}


def event(started: dict, status: str, created_at: int, **kwargs) -> dict:  # noqa: ANN003
    return didit_event(started["session"], status, vendor_data=started["user"], created_at=created_at, **kwargs)


def kyc_status(api: TestClient, started: dict) -> str:
    return api.get("/v1/me", headers=started["headers"]).json()["kyc_status"]


def test_approved_webhook_approves_the_user_and_unlocks_actions(api: TestClient, db: Session, started: dict) -> None:
    assert api.get("/v1/me/eligibility", headers=started["headers"]).json()["restricted_actions"][0]["allowed"] is False

    response = send_didit(api, event(started, "Approved", T0))
    assert response.status_code == 200
    assert response.json() == {"received": True, "outcome": "applied"}
    assert kyc_status(api, started) == "approved"

    eligibility = api.get("/v1/me/eligibility", headers=started["headers"]).json()
    assert all(a["allowed"] for a in eligibility["restricted_actions"])
    assert eligibility["limits"]["tier"] == "tier_1_verified"

    record = db.scalars(select(WebhookEventRecord)).one()
    assert (record.provider, record.outcome, record.provider_status) == ("didit", "applied", "Approved")
    change = db.scalars(select(AuditLog).where(AuditLog.action == "kyc.status_changed")).one()
    assert change.details["source"] == "webhook" and change.details["user_status_to"] == "approved"
    assert db.scalar(select(User.kyc_approved_at)) is not None


def test_personal_data_in_the_webhook_is_never_stored(db: Session, api: TestClient, started: dict) -> None:
    send_didit(api, event(started, "Approved", T0))
    everything = " ".join(
        str(row)
        for model in (WebhookEventRecord, AuditLog, KycVerification)
        for row in db.execute(select(model.__table__)).all()
    )
    assert "Testy" not in everything and "McTest" not in everything


def test_duplicate_webhook_is_processed_once(api: TestClient, db: Session, started: dict) -> None:
    payload = event(started, "Approved", T0, event_id="evt-same")
    assert send_didit(api, payload).json()["outcome"] == "applied"
    # Didit retries with a fresh timestamp (and so a fresh signature) but the same event_id.
    retry = {**payload, "timestamp": int(time.time()) + 1}
    assert send_didit(api, retry).json() == {"received": True, "outcome": "duplicate"}
    assert db.scalar(select(func.count()).select_from(WebhookEventRecord)) == 1
    assert db.scalar(select(func.count()).where(AuditLog.action == "kyc.status_changed")) == 1


def test_concurrent_duplicates_apply_exactly_once(api: TestClient, db: Session, started: dict) -> None:
    payload = event(started, "Approved", T0, event_id="evt-burst")
    barrier = threading.Barrier(5)
    outcomes: list[str] = []

    def deliver() -> None:
        barrier.wait()
        outcomes.append(send_didit(api, payload).json()["outcome"])

    threads = [threading.Thread(target=deliver) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(outcomes) == ["applied"] + ["duplicate"] * 4
    assert db.scalar(select(func.count()).where(AuditLog.action == "kyc.status_changed")) == 1


def test_late_out_of_order_event_is_ignored(api: TestClient, started: dict) -> None:
    assert send_didit(api, event(started, "In Review", T0 + 20)).json()["outcome"] == "applied"
    assert kyc_status(api, started) == "pending_review"
    # An older "In Progress" arrives late: it must not drag the status back.
    assert send_didit(api, event(started, "In Progress", T0 + 10)).json()["outcome"] == "ignored_stale"
    assert kyc_status(api, started) == "pending_review"


def test_same_second_events_keep_the_further_state(api: TestClient, started: dict) -> None:
    assert send_didit(api, event(started, "In Review", T0)).json()["outcome"] == "applied"
    assert send_didit(api, event(started, "In Progress", T0)).json()["outcome"] == "ignored_stale"
    assert kyc_status(api, started) == "pending_review"


def test_a_decision_never_reverts_to_in_progress(api: TestClient, db: Session, started: dict) -> None:
    send_didit(api, event(started, "Approved", T0))
    # Even with a NEWER timestamp, a progress update can't undo a decision.
    for status in ("In Progress", "Not Started", "Resubmitted", "In Review", "Abandoned"):
        assert send_didit(api, event(started, status, T0 + 50)).json()["outcome"] == "ignored_final", status
    assert kyc_status(api, started) == "approved"
    outcomes = db.scalars(select(WebhookEventRecord.outcome)).all()
    assert outcomes.count("ignored_final") == 5  # each one is still recorded, so we can show it was seen


def test_newer_reviewer_decision_overrides_and_is_audited(api: TestClient, db: Session, started: dict) -> None:
    send_didit(api, event(started, "Approved", T0))
    assert send_didit(api, event(started, "Declined", T0 + 3600)).json()["outcome"] == "applied"
    assert kyc_status(api, started) == "rejected"
    blocked = api.get("/v1/me/eligibility", headers=started["headers"]).json()
    assert blocked["restricted_actions"][0]["reason_code"] == "kyc_required"
    changes = db.scalars(select(AuditLog.details).where(AuditLog.action == "kyc.status_changed")).all()
    assert [c["to"] for c in changes] == ["approved", "rejected"]


def test_expired_approval_requires_reverification(api: TestClient, started: dict, fake_kyc) -> None:  # noqa: ANN001
    send_didit(api, event(started, "Approved", T0))
    assert send_didit(api, event(started, "Kyc Expired", T0 + 10)).json()["outcome"] == "applied"
    assert kyc_status(api, started) == "reverification_required"
    assert api.get("/v1/me/eligibility", headers=started["headers"]).json()["limits"]["tier"] == "tier_0_unverified"
    # The user can verify again.
    fake_kyc.close_session(started["user"])
    again = api.post("/v1/kyc/sessions", headers=started["headers"]).json()
    assert again["resumed"] is False and again["kyc_status"] == "in_progress"


def test_resubmission_request_means_action_required(api: TestClient, started: dict) -> None:
    send_didit(api, event(started, "In Review", T0))
    assert send_didit(api, event(started, "Resubmitted", T0 + 5)).json()["outcome"] == "applied"
    assert kyc_status(api, started) == "action_required"
    status = api.get("/v1/kyc", headers=started["headers"]).json()
    assert status["resume_url"] is not None  # they continue on the same session


def test_events_we_cant_use_are_acknowledged_but_change_nothing(api: TestClient, db: Session, started: dict) -> None:
    unknown_session = didit_event("not-ours", "Approved", vendor_data=started["user"], created_at=T0)
    assert send_didit(api, unknown_session).json()["outcome"] == "ignored_unknown_session"

    wrong_user = didit_event(started["session"], "Approved", vendor_data="someone-else", created_at=T0)
    assert send_didit(api, wrong_user).json()["outcome"] == "ignored_user_mismatch"

    odd_status = event(started, "Super Approved", T0)
    assert send_didit(api, odd_status).json()["outcome"] == "ignored_unknown_status"

    other_type = event(started, "Approved", T0, webhook_type="investigator.report.ready", event_id="evt-other")
    assert send_didit(api, other_type).json()["outcome"] == "ignored_type"

    assert kyc_status(api, started) == "in_progress"
    assert db.scalar(select(func.count()).select_from(WebhookEventRecord)) == 4


def test_forged_or_replayed_webhooks_are_rejected_and_not_recorded(api: TestClient, db: Session, started: dict) -> None:
    payload = event(started, "Approved", T0)
    assert send_didit(api, payload, secret="wrong-secret").status_code == 401
    assert send_didit(api, payload, ts=int(time.time()) - 600).status_code == 401  # captured 10 minutes ago
    tampered = json.dumps({**payload, "status": "Approved", "vendor_data": started["user"]}).encode()
    response = api.post("/webhooks/didit", content=tampered, headers={"x-signature-v2": "0" * 64})
    assert response.status_code == 401
    assert db.scalar(select(func.count()).select_from(WebhookEventRecord)) == 0
    assert kyc_status(api, started) == "in_progress"


# --- Lookup declines are fixable (Action required); liveness failures are Rejected ---


@pytest.mark.parametrize(
    ("decision", "reason", "words"),
    [
        (lookup_decision("no_match"), "id_not_found", "couldn't find a record"),
        (lookup_decision("no_match", number_found=True), "details_mismatch", "doesn't match"),
        (lookup_decision("partial_match"), "details_mismatch", "doesn't match"),
        (lookup_decision("provider_error"), "provider_unavailable", "isn't your fault"),
    ],
)
def test_lookup_decline_means_action_required_and_a_new_session_is_allowed(
    api: TestClient,
    db: Session,
    started: dict,
    fake_kyc,
    decision: dict,
    reason: str,
    words: str,  # noqa: ANN001
) -> None:
    response = send_didit(api, event(started, "Declined", T0, decision=decision))
    assert response.json()["outcome"] == "applied"
    status = api.get("/v1/kyc", headers=started["headers"]).json()
    assert status["kyc_status"] == "action_required"
    assert status["current"]["state"] == "lookup_failed"
    assert status["current"]["check_status"] == "rejected"  # normalized provider status stays "rejected"
    assert status["current"]["decline_reason"] == reason
    assert words in status["reason_message"]
    assert status["can_start_new"] is True

    fake_kyc.close_session(started["user"])  # Didit gives a new session once one is finished
    again = api.post("/v1/kyc/sessions", headers=started["headers"]).json()
    assert again["resumed"] is False and again["kyc_status"] == "in_progress"
    change = db.scalars(select(AuditLog.details).where(AuditLog.action == "kyc.status_changed")).first()
    assert change["reason"] == reason and change["user_status_to"] == "action_required"


def test_registry_outage_does_not_use_up_an_attempt(api: TestClient, started: dict) -> None:
    send_didit(api, event(started, "Declined", T0, decision=lookup_decision("provider_error")))
    assert api.get("/v1/kyc", headers=started["headers"]).json()["attempts_used"] == 0


def test_wrong_number_does_use_up_an_attempt(api: TestClient, started: dict) -> None:
    send_didit(api, event(started, "Declined", T0, decision=lookup_decision("no_match")))
    assert api.get("/v1/kyc", headers=started["headers"]).json()["attempts_used"] == 1


def test_liveness_failure_is_rejected(api: TestClient, started: dict) -> None:
    send_didit(api, event(started, "Declined", T0, decision=lookup_decision("match", liveness="Declined")))
    status = api.get("/v1/kyc", headers=started["headers"]).json()
    assert (status["kyc_status"], status["current"]["decline_reason"]) == ("rejected", "liveness_failed")
    assert "selfie" in status["reason_message"]


def test_the_typed_identity_number_is_never_stored(api: TestClient, db: Session, started: dict) -> None:
    send_didit(api, event(started, "Declined", T0, decision=lookup_decision("no_match", number_found=True)))
    everything = " ".join(
        str(row)
        for model in (WebhookEventRecord, AuditLog, KycVerification)
        for row in db.execute(select(model.__table__)).all()
    )
    assert FAKE_BVN not in everything


def test_lookup_failure_is_final_for_that_session(api: TestClient, started: dict) -> None:
    send_didit(api, event(started, "Declined", T0, decision=lookup_decision("no_match")))
    late = send_didit(api, event(started, "In Progress", T0 + 5, event_id="evt-late-progress"))
    assert late.json()["outcome"] == "ignored_final"
    assert kyc_status(api, started) == "action_required"


def test_pending_review_is_still_handled_if_didit_ever_sends_it(api: TestClient, started: dict) -> None:
    assert send_didit(api, event(started, "In Review", T0)).json()["outcome"] == "applied"
    assert kyc_status(api, started) == "pending_review"
