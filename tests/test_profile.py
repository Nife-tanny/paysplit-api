"""Profile setup (FR-03) and onboarding progress on /v1/me (FR-02)."""

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AuditLog, User
from app.providers.email import InMemoryEmailSender
from tests.helpers import signed_in_user
from tests.kyc_helpers import FakeVerificationProvider, complete_profile


def test_me_shows_onboarding_steps_before_profile(api: TestClient, outbox: InMemoryEmailSender) -> None:
    headers = signed_in_user(api, outbox)
    body = api.get("/v1/me", headers=headers).json()
    assert body["profile"] == {"country": None, "phone": None, "completed": False, "completed_at": None}
    assert body["kyc_status"] == "not_started"
    assert body["kyc_status_label"] == "Not started"
    assert body["onboarding"]["steps"] == [
        {"step": "email_verification", "done": True},
        {"step": "profile", "done": False},
        {"step": "identity_verification", "done": False},
    ]
    assert "PUT /v1/me/profile" in body["onboarding"]["next_step"]
    assert body["onboarding"]["complete"] is False


def test_profile_saves_country_and_phone_in_e164(api: TestClient, outbox: InMemoryEmailSender, db: Session) -> None:
    headers = signed_in_user(api, outbox)
    response = api.put("/v1/me/profile", json={"country": "ng", "phone": "0803 123 4567"}, headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["profile"]["country"] == "NG"
    assert body["profile"]["phone"] == "+2348031234567"
    assert body["profile"]["completed"] is True
    # Next step moves on to identity verification; the profile step is not repeated (FR-02).
    assert "POST /v1/kyc/sessions" in body["onboarding"]["next_step"]

    # The same number written internationally is the same number: no change, no new audit entry.
    again = api.put("/v1/me/profile", json={"country": "NG", "phone": "+234 803 123 4567"}, headers=headers)
    assert again.status_code == 200
    actions = db.scalars(select(AuditLog.action).where(AuditLog.action.like("profile.%"))).all()
    assert actions == ["profile.completed"]


def test_profile_audit_never_contains_the_phone_number(
    api: TestClient, outbox: InMemoryEmailSender, db: Session
) -> None:
    headers = signed_in_user(api, outbox)
    complete_profile(api, headers)
    api.put("/v1/me/profile", json={"country": "NG", "phone": "07012345678"}, headers=headers)
    entries = db.scalars(select(AuditLog).where(AuditLog.action.like("profile.%"))).all()
    assert [e.action for e in entries] == ["profile.completed", "profile.updated"]
    assert entries[1].details == {"fields": ["phone"], "country": "NG"}
    assert all("803" not in str(e.details) and "701" not in str(e.details) for e in entries)


def test_invalid_phone_numbers_are_rejected_without_echoing_them(api: TestClient, outbox: InMemoryEmailSender) -> None:
    headers = signed_in_user(api, outbox)
    for phone in ["12345", "+14155552671", "0803123456", "abcdefghij"]:  # short, US number, one digit short, letters
        response = api.put("/v1/me/profile", json={"country": "NG", "phone": phone}, headers=headers)
        assert response.status_code == 422, phone
        assert response.json()["error"]["code"] == "invalid_phone"
        assert phone not in response.text


def test_unsupported_country_and_missing_fields(api: TestClient, outbox: InMemoryEmailSender) -> None:
    headers = signed_in_user(api, outbox)
    response = api.put("/v1/me/profile", json={"country": "GH", "phone": "0241234567"}, headers=headers)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "country_not_supported"
    assert response.json()["error"]["details"] == {"supported_countries": ["NG"]}

    assert api.put("/v1/me/profile", json={"country": "NG"}, headers=headers).status_code == 422
    assert api.put("/v1/me/profile", json={"phone": "08031234567"}, headers=headers).status_code == 422
    extra = {"country": "NG", "phone": "08031234567", "kyc_status": "approved"}  # can't self-approve
    assert api.put("/v1/me/profile", json=extra, headers=headers).status_code == 422


def test_country_is_locked_once_verification_started(
    api: TestClient, outbox: InMemoryEmailSender, db: Session, fake_kyc: FakeVerificationProvider
) -> None:
    headers = signed_in_user(api, outbox)
    complete_profile(api, headers)
    assert api.post("/v1/kyc/sessions", headers=headers).status_code == 200

    # Pretend a second country were supported: changing to it is still refused.
    from app.services import profile

    profile.KNOWN_COUNTRIES["GH"] = profile.CountryInfo("GH", "Ghana", "+233", ("ghana_card",))
    try:
        from app.providers.registry import build_paystack, get_verification_router
        from app.providers.router import RegionRouter

        router = RegionRouter(
            verification={"NG": lambda: fake_kyc, "GH": lambda: fake_kyc},
            payments={"NG": build_paystack, "GH": build_paystack},
        )
        api.app.dependency_overrides[get_verification_router] = lambda: router
        response = api.put("/v1/me/profile", json={"country": "GH", "phone": "0241234567"}, headers=headers)
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "country_locked"
    finally:
        del profile.KNOWN_COUNTRIES["GH"]

    # Changing only the phone is still fine.
    assert api.put("/v1/me/profile", json={"country": "NG", "phone": "09012345678"}, headers=headers).status_code == 200
    assert db.scalar(select(User.country)) == "NG"


def test_countries_endpoint_lists_only_supported_countries(api: TestClient) -> None:
    body = api.get("/v1/countries").json()
    assert body == [{"code": "NG", "name": "Nigeria", "calling_code": "+234", "id_types": ["bvn", "nin"]}]


def test_profile_requires_a_customer_token(api: TestClient, outbox: InMemoryEmailSender, db: Session) -> None:
    assert api.put("/v1/me/profile", json={"country": "NG", "phone": "08031234567"}).status_code == 401
    assert api.get("/v1/me").status_code == 401
    from tests.test_admin_ledger import admin_headers

    admin = admin_headers(api, db)
    assert api.put("/v1/me/profile", json={"country": "NG", "phone": "08031234567"}, headers=admin).status_code == 403
