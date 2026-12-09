"""Pre-KYC restrictions (FR-06) and tiered limits (Scope §3).

The endpoints that move money arrive in stages 4-7. To prove the guard works
TODAY, these tests mount a tiny route protected by `require_eligible` on the
real app and call it directly, the way an attacker skipping the UI would.
"""

from datetime import UTC, datetime
from typing import Annotated

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api.deps import AuthenticatedUser, require_eligible
from app.core.errors import AppError
from app.models.kyc import KycStatus
from app.models.user import User
from app.providers.email import InMemoryEmailSender
from app.services import limits
from app.services.eligibility import RestrictedAction, blocker_for, ensure_allowed
from tests.helpers import signed_in_user
from tests.kyc_helpers import complete_profile

NAIRA = 100


def user(**overrides) -> User:  # noqa: ANN003
    values = {
        "email": "u@example.com",
        "first_name": "U",
        "last_name": "S",
        "password_hash": "x",
        "email_verified_at": datetime.now(UTC),
        "country": "NG",
        "phone_e164": "+2348031234567",
        "kyc_status": KycStatus.APPROVED.value,
    }
    values.update(overrides)
    return User(**values)


# --- Who is blocked, and why -------------------------------------------------


def test_blockers_follow_onboarding_order() -> None:
    assert blocker_for(user(email_verified_at=None, country=None)).code == "email_not_verified"
    assert blocker_for(user(country=None, kyc_status="not_started")).code == "profile_incomplete"
    assert blocker_for(user(kyc_status="in_progress")).code == "kyc_required"
    assert blocker_for(user()) is None


@pytest.mark.parametrize("status", [s for s in KycStatus if s is not KycStatus.APPROVED])
def test_every_status_except_approved_blocks_every_restricted_action(status: KycStatus) -> None:
    for action in RestrictedAction:
        with pytest.raises(AppError) as info:
            ensure_allowed(user(kyc_status=status.value), action)
        assert info.value.status_code == 403
        assert info.value.code == "kyc_required"
        assert info.value.details["action"] == action.value
        assert info.value.details["kyc_status"] == status.value


def test_pending_review_is_never_treated_as_approved() -> None:
    assert user(kyc_status="pending_review").is_kyc_approved is False
    assert limits.limits_for(user(kyc_status="pending_review")) is limits.UNVERIFIED


@pytest.fixture
def guarded_client(api: TestClient) -> TestClient:
    """The real app plus one route that stands in for a future money-moving endpoint."""

    @api.app.post("/test-only/run-split")
    def run_split(
        current: Annotated[AuthenticatedUser, Depends(require_eligible(RestrictedAction.RUN_SPLIT))],
    ) -> dict:
        return {"ran": True}

    return api


def test_direct_api_call_cannot_bypass_kyc(
    guarded_client: TestClient, outbox: InMemoryEmailSender, db: Session
) -> None:
    headers = signed_in_user(guarded_client, outbox)
    assert guarded_client.post("/test-only/run-split").status_code == 401

    response = guarded_client.post("/test-only/run-split", headers=headers)
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "profile_incomplete"

    complete_profile(guarded_client, headers)
    response = guarded_client.post("/test-only/run-split", headers=headers)
    error = response.json()["error"]
    assert (response.status_code, error["code"]) == (403, "kyc_required")
    assert error["details"] == {
        "action": "run_split",
        "kyc_status": "not_started",
        "next_step": "Start identity verification: POST /v1/kyc/sessions, then open the returned link.",
    }

    # Once approved (here set the way the KYC service would), the same call goes through.
    db.query(User).update({User.kyc_status: "approved"})
    db.commit()
    assert guarded_client.post("/test-only/run-split", headers=headers).json() == {"ran": True}


def test_eligibility_endpoint_explains_what_is_blocked(api: TestClient, outbox: InMemoryEmailSender) -> None:
    headers = signed_in_user(api, outbox)
    complete_profile(api, headers)
    body = api.get("/v1/me/eligibility", headers=headers).json()
    assert body["kyc_status"] == "not_started"
    assert "Create and edit wallets" in body["allowed_before_verification"]
    assert {a["action"] for a in body["restricted_actions"]} == {a.value for a in RestrictedAction}
    assert all(not a["allowed"] and a["reason_code"] == "kyc_required" for a in body["restricted_actions"])
    assert body["limits"]["tier"] == "tier_0_unverified"
    assert body["limits"]["single_transfer_max"] == {"amount_kobo": 0, "currency": "NGN", "formatted": "₦0.00"}


def test_wallets_stay_available_before_kyc(api: TestClient, outbox: InMemoryEmailSender) -> None:
    """FR-06 allows configuration before KYC: the guard must not block it."""
    headers = signed_in_user(api, outbox)
    response = api.post("/v1/wallets", json={"name": "Rent", "category": "rent"}, headers=headers)
    assert response.status_code == 201


# --- Limits --------------------------------------------------------------------


def test_unverified_users_can_send_nothing() -> None:
    with pytest.raises(AppError) as info:
        limits.check_transfer(user(kyc_status="in_progress"), 1, sent_today_kobo=0)
    assert info.value.code == "single_transfer_limit_exceeded"
    assert limits.payin_within_limit(user(kyc_status="in_progress"), 1) is False


def test_verified_single_transfer_limit_boundary() -> None:
    verified = user()
    limits.check_transfer(verified, 1_000_000 * NAIRA, sent_today_kobo=0)  # exactly the limit: allowed
    with pytest.raises(AppError) as info:
        limits.check_transfer(verified, 1_000_000 * NAIRA + 1, sent_today_kobo=0)  # one kobo over
    assert info.value.status_code == 422
    assert info.value.details["single_transfer_max_kobo"] == 100_000_000


def test_verified_daily_transfer_limit() -> None:
    verified = user()
    limits.check_transfer(verified, 1_000_000 * NAIRA, sent_today_kobo=4_000_000 * NAIRA)  # lands exactly on ₦5m
    with pytest.raises(AppError) as info:
        limits.check_transfer(verified, 1, sent_today_kobo=5_000_000 * NAIRA)
    assert info.value.code == "daily_transfer_limit_exceeded"
    assert info.value.details["remaining_today_kobo"] == 0


def test_limit_checks_refuse_non_integer_amounts() -> None:
    for bad in (1.5, True, 0, -100):
        with pytest.raises(ValueError):
            limits.check_transfer(user(), bad, sent_today_kobo=0)  # type: ignore[arg-type]


def test_salary_payin_limit() -> None:
    assert limits.payin_within_limit(user(), 20_000_000 * NAIRA) is True
    assert limits.payin_within_limit(user(), 20_000_000 * NAIRA + 1) is False


def test_daily_limits_reset_at_lagos_midnight_not_utc() -> None:
    # 23:30 UTC on Dec 9 is already 00:30 on Dec 10 in Lagos (UTC+1).
    start = limits.lagos_day_start(datetime(2026, 12, 9, 23, 30, tzinfo=UTC))
    assert start.astimezone(UTC) == datetime(2026, 12, 9, 23, 0, tzinfo=UTC)
    start = limits.lagos_day_start(datetime(2026, 12, 9, 22, 30, tzinfo=UTC))
    assert start.astimezone(UTC) == datetime(2026, 12, 8, 23, 0, tzinfo=UTC)
