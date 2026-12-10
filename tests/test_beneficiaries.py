"""Banks, account-name lookup and beneficiaries (FR-12, FR-13), stage 4."""

import threading

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import AuditLog, Beneficiary, ResolvedAccountName
from app.services import account_names
from tests.stage4_helpers import (
    DEMO_ACCOUNT,
    DEMO_BANK,
    DEMO_NAME,
    FakeResolver,
    Providers,
    activate,
    add_beneficiary,
    add_rule,
    approve_kyc,
    user,
)

RESOLVE = "/v1/beneficiaries/resolve-account"


@pytest.fixture
def ada(api: TestClient, outbox, providers: Providers) -> dict[str, str]:  # noqa: ANN001
    return user(api, outbox)


# --- Banks ---


def test_bank_list_comes_from_the_payment_provider_and_is_cached(api: TestClient, ada: dict, providers: Providers):
    first = api.get("/v1/banks", headers=ada).json()
    assert first["source"] == "provider"
    assert {"code": "044", "name": "Access Bank"} in first["data"]
    api.get("/v1/banks", headers=ada)
    assert providers.payments.list_calls == 1  # second call served from the cache


def test_bank_list_falls_back_to_built_in_banks_when_provider_is_down(api: TestClient, ada: dict, providers):  # noqa: ANN001
    providers.payments.fail = True
    body = api.get("/v1/banks", headers=ada).json()
    assert body["source"] == "fallback"
    assert {"code": "057", "name": "Zenith Bank"} in body["data"]


def test_banks_need_sign_in(api: TestClient, providers: Providers) -> None:
    assert api.get("/v1/banks").status_code == 401


# --- Account-name lookup + cache ---


def test_resolve_returns_the_name_masked_number_and_caches_it(
    api: TestClient,
    outbox,
    db: Session,
    ada: dict,
    providers: Providers,  # noqa: ANN001
) -> None:
    body = api.post(RESOLVE, json={"bank_code": DEMO_BANK, "account_number": DEMO_ACCOUNT}, headers=ada).json()
    assert body["name_status"] == "verified" and body["account_name"] == DEMO_NAME
    assert body["account_number_masked"] == "******0031" and body["bank_name"] == "Access Bank"
    assert DEMO_ACCOUNT not in str(body)  # never echo the full number

    # Same account again, even by ANOTHER user: answered from the cache, no second provider call.
    bola = user(api, outbox, "bola@example.com")
    again = api.post(RESOLVE, json={"bank_code": DEMO_BANK, "account_number": DEMO_ACCOUNT}, headers=bola).json()
    assert again["account_name"] == DEMO_NAME
    assert providers.resolver.calls == [(DEMO_BANK, DEMO_ACCOUNT)]
    assert db.scalar(select(func.count()).select_from(ResolvedAccountName)) == 1


def test_resolve_unknown_account_is_422_and_not_cached(api: TestClient, db: Session, ada: dict) -> None:
    response = api.post(RESOLVE, json={"bank_code": "044", "account_number": "1234567890"}, headers=ada)
    assert (response.status_code, response.json()["error"]["code"]) == (422, "account_not_found")
    assert db.scalar(select(func.count()).select_from(ResolvedAccountName)) == 0


def test_resolve_during_outage_is_unverified_and_the_outage_is_not_cached(
    api: TestClient, db: Session, ada: dict, providers: Providers
) -> None:
    providers.resolver.down = True
    body = api.post(RESOLVE, json={"bank_code": DEMO_BANK, "account_number": DEMO_ACCOUNT}, headers=ada).json()
    assert body["name_status"] == "unverified" and body["account_name"] is None
    assert db.scalar(select(func.count()).select_from(ResolvedAccountName)) == 0
    providers.resolver.down = False
    body = api.post(RESOLVE, json={"bank_code": DEMO_BANK, "account_number": DEMO_ACCOUNT}, headers=ada).json()
    assert body["name_status"] == "verified"  # asked the provider again once it recovered


def test_resolve_rejects_unsupported_bank_and_bad_numbers(api: TestClient, ada: dict, providers: Providers) -> None:
    unsupported = api.post(RESOLVE, json={"bank_code": "999", "account_number": DEMO_ACCOUNT}, headers=ada)
    assert (unsupported.status_code, unsupported.json()["error"]["code"]) == (422, "bank_not_supported")
    for bad in ("069000003", "06900000311", "06900000ab", 690000031):
        response = api.post(RESOLVE, json={"bank_code": DEMO_BANK, "account_number": bad}, headers=ada)
        assert response.status_code == 422, bad
    assert providers.resolver.calls == []  # nothing invalid reaches the provider


def test_per_user_lookup_limit(api: TestClient, ada: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """Name lookup can be abused to harvest names, so each user gets a small hourly budget."""
    monkeypatch.setattr(account_names, "USER_LOOKUPS_PER_HOUR", 3)
    codes = [
        api.post(RESOLVE, json={"bank_code": DEMO_BANK, "account_number": DEMO_ACCOUNT}, headers=ada).status_code
        for _ in range(4)
    ]
    assert codes == [200, 200, 200, 429]


# --- Create ---


def test_create_beneficiary_before_kyc_with_verified_name(api: TestClient, db: Session, ada: dict) -> None:
    body = add_beneficiary(api, ada, narration="Monthly upkeep")
    assert body["name_status"] == "verified" and body["account_name"] == DEMO_NAME
    assert body["account_number_masked"] == "******0031" and DEMO_ACCOUNT not in str(body)
    assert (body["bank_name"], body["category"], body["status"], body["split_rule"]) == (
        "Access Bank",
        "family",
        "active",
        None,
    )
    log = db.scalars(select(AuditLog).where(AuditLog.action == "beneficiary.created")).one()
    assert DEMO_ACCOUNT not in str(log.details)  # no account number in the audit log


def test_create_when_every_provider_is_down_saves_unverified_then_verify_name_fixes_it(
    api: TestClient, db: Session, ada: dict, providers: Providers
) -> None:
    providers.resolver.down = True
    body = add_beneficiary(api, ada)
    assert body["name_status"] == "unverified" and body["account_name"] is None

    still_down = api.post(f"/v1/beneficiaries/{body['id']}/verify-name", headers=ada).json()
    assert still_down["name_status"] == "unverified"

    providers.resolver.down = False
    fixed = api.post(f"/v1/beneficiaries/{body['id']}/verify-name", headers=ada).json()
    assert fixed["name_status"] == "verified" and fixed["account_name"] == DEMO_NAME
    assert db.scalar(select(func.count()).where(AuditLog.action == "beneficiary.name_verified")) == 1


def test_create_with_invalid_account_saves_nothing(api: TestClient, db: Session, ada: dict) -> None:
    body = {"name": "X", "category": "other", "bank_code": "044", "account_number": "1234567890"}
    response = api.post("/v1/beneficiaries", json=body, headers=ada)
    assert (response.status_code, response.json()["error"]["code"]) == (422, "account_not_found")
    assert db.scalar(select(func.count()).select_from(Beneficiary)) == 0


def test_duplicate_account_is_refused_without_a_lookup(api: TestClient, ada: dict, providers: Providers) -> None:
    add_beneficiary(api, ada)
    calls_before = len(providers.resolver.calls)
    body = {"name": "Mum again", "category": "family", "bank_code": DEMO_BANK, "account_number": DEMO_ACCOUNT}
    response = api.post("/v1/beneficiaries", json=body, headers=ada)
    assert (response.status_code, response.json()["error"]["code"]) == (409, "beneficiary_exists")
    assert len(providers.resolver.calls) == calls_before


def test_concurrent_creates_of_the_same_account_save_one(api: TestClient, db: Session, ada: dict) -> None:
    body = {"name": "Mum", "category": "family", "bank_code": DEMO_BANK, "account_number": DEMO_ACCOUNT}
    barrier, codes = threading.Barrier(4), []

    def create() -> None:
        barrier.wait()
        codes.append(api.post("/v1/beneficiaries", json=body, headers=ada).status_code)

    threads = [threading.Thread(target=create) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(codes) == [201, 409, 409, 409]
    assert db.scalar(select(func.count()).select_from(Beneficiary)) == 1


def test_unknown_fields_and_missing_fields_are_rejected(api: TestClient, ada: dict) -> None:
    base = {"name": "Mum", "category": "family", "bank_code": DEMO_BANK, "account_number": DEMO_ACCOUNT}
    assert api.post("/v1/beneficiaries", json={**base, "account_name": "Fake"}, headers=ada).status_code == 422
    assert api.post("/v1/beneficiaries", json={**base, "category": "casino"}, headers=ada).status_code == 422
    assert (
        api.post("/v1/beneficiaries", json={k: v for k, v in base.items() if k != "name"}, headers=ada).status_code
        == 422
    )


# --- Read, edit, delete ---


def test_list_filter_and_detail(api: TestClient, ada: dict, providers: Providers) -> None:
    providers.resolver.names[("058", "0123456789")] = "Landlord Ltd"
    mum = add_beneficiary(api, ada)
    add_beneficiary(api, ada, name="Landlord", category="rent", bank_code="058", account_number="0123456789")
    listed = api.get("/v1/beneficiaries", headers=ada).json()
    assert listed["pagination"]["total"] == 2 and [b["name"] for b in listed["data"]] == ["Mum", "Landlord"]
    rent = api.get("/v1/beneficiaries?category=rent", headers=ada).json()
    assert [b["name"] for b in rent["data"]] == ["Landlord"]
    assert api.get(f"/v1/beneficiaries/{mum['id']}", headers=ada).json()["account_name"] == DEMO_NAME


def test_edit_details(api: TestClient, db: Session, ada: dict) -> None:
    b = add_beneficiary(api, ada)
    body = api.patch(
        f"/v1/beneficiaries/{b['id']}", json={"name": "Mother", "category": "personal", "narration": "Hi"}, headers=ada
    ).json()
    assert (body["name"], body["category"], body["narration"]) == ("Mother", "personal", "Hi")
    cleared = api.patch(f"/v1/beneficiaries/{b['id']}", json={"narration": None}, headers=ada).json()
    assert cleared["narration"] is None


def test_changing_the_account_rechecks_the_name(api: TestClient, db: Session, ada: dict, providers: Providers) -> None:
    providers.resolver.names[("058", "0123456789")] = "New Person"
    b = add_beneficiary(api, ada)
    body = api.patch(
        f"/v1/beneficiaries/{b['id']}", json={"bank_code": "058", "account_number": "0123456789"}, headers=ada
    ).json()
    assert (body["account_name"], body["bank_name"], body["account_number_masked"]) == (
        "New Person",
        "GTBank Plc",
        "******6789",
    )
    assert db.scalar(select(func.count()).where(AuditLog.action == "beneficiary.account_changed")) == 1
    bad = api.patch(f"/v1/beneficiaries/{b['id']}", json={"account_number": "1111111111"}, headers=ada)
    assert (bad.status_code, bad.json()["error"]["code"]) == (422, "account_not_found")


def test_account_change_refused_while_an_active_rule_pays_it(
    api: TestClient, db: Session, ada: dict, providers: Providers
) -> None:
    """A stolen session must not be able to silently redirect an active salary split."""
    providers.resolver.names[("058", "0123456789")] = "Someone Else"
    approve_kyc(db)
    b = add_beneficiary(api, ada)
    rule = add_rule(api, ada, b, destination_type="beneficiary")
    assert activate(api, ada, rule["id"]).status_code == 200

    change = {"bank_code": "058", "account_number": "0123456789"}
    refused = api.patch(f"/v1/beneficiaries/{b['id']}", json=change, headers=ada)
    assert (refused.status_code, refused.json()["error"]["code"]) == (409, "rule_active")

    api.post(f"/v1/split-rules/{rule['id']}/pause", headers=ada)
    assert api.patch(f"/v1/beneficiaries/{b['id']}", json=change, headers=ada).status_code == 200


def test_delete_refused_while_a_rule_points_here_then_archives(api: TestClient, ada: dict) -> None:
    b = add_beneficiary(api, ada)
    rule = add_rule(api, ada, b, destination_type="beneficiary")
    refused = api.delete(f"/v1/beneficiaries/{b['id']}", headers=ada)
    assert (refused.status_code, refused.json()["error"]["code"]) == (409, "destination_has_rule")
    assert refused.json()["error"]["details"]["split_rule_id"] == rule["id"]

    assert api.delete(f"/v1/split-rules/{rule['id']}", headers=ada).status_code == 204
    assert api.delete(f"/v1/beneficiaries/{b['id']}", headers=ada).status_code == 204
    assert api.delete(f"/v1/beneficiaries/{b['id']}", headers=ada).status_code == 204  # twice = same result
    assert api.get("/v1/beneficiaries", headers=ada).json()["data"] == []
    archived = api.get("/v1/beneficiaries?include_deleted=true", headers=ada).json()["data"]
    assert [x["status"] for x in archived] == ["deleted"]
    # History stays readable, and the same account can be saved again.
    assert api.get(f"/v1/beneficiaries/{b['id']}", headers=ada).json()["status"] == "deleted"
    add_beneficiary(api, ada)


# --- Access control ---


def test_user_b_cannot_touch_user_a_beneficiaries(api: TestClient, outbox, ada: dict) -> None:  # noqa: ANN001
    b = add_beneficiary(api, ada)
    bola = user(api, outbox, "bola@example.com")
    url = f"/v1/beneficiaries/{b['id']}"
    assert api.get(url, headers=bola).status_code == 404
    assert api.patch(url, json={"name": "Mine now"}, headers=bola).status_code == 404
    assert api.patch(url, json={"account_number": "0123456789"}, headers=bola).status_code == 404
    assert api.post(f"{url}/verify-name", headers=bola).status_code == 404
    assert api.delete(url, headers=bola).status_code == 404
    assert api.get("/v1/beneficiaries", headers=bola).json()["data"] == []
    assert api.get(url, headers=ada).json()["name"] == "Mum"


def test_beneficiary_endpoints_need_a_customer_token(api: TestClient, providers: Providers) -> None:
    assert api.get("/v1/beneficiaries").status_code == 401
    assert api.post(RESOLVE, json={"bank_code": DEMO_BANK, "account_number": DEMO_ACCOUNT}).status_code == 401
    bogus = {"Authorization": "Bearer not-a-token"}
    assert api.post("/v1/beneficiaries", json={}, headers=bogus).status_code == 401


def test_primary_down_and_fallback_not_found_saves_unverified_not_422(
    api: TestClient, db: Session, ada: dict, providers: Providers
) -> None:
    """The bug: Flutterwave down + Paystack "not found" (its test mode can't see most real
    accounts) used to answer 422. Nife's stage 4 rule says: save as "name unverified"."""
    from app.providers.account_lookup import FallbackAccountNameResolver
    from app.providers.registry import get_account_name_resolver

    primary_down = FakeResolver()
    primary_down.down = True
    fallback = FakeResolver()
    fallback.names = {}  # answers "not found" for everything
    chain = FallbackAccountNameResolver([primary_down, fallback])
    api.app.dependency_overrides[get_account_name_resolver] = lambda: chain  # type: ignore[attr-defined]

    response = api.post(
        "/v1/beneficiaries",
        json={"name": "Mum", "category": "family", "bank_code": "058", "account_number": "0123456789"},
        headers=ada,
    )
    assert response.status_code == 201
    assert response.json()["name_status"] == "unverified" and response.json()["account_name"] is None
    assert len(primary_down.calls) == 1 and len(fallback.calls) == 1
    assert db.scalar(select(func.count()).select_from(ResolvedAccountName)) == 0  # nothing cached
