"""Split rules (FR-14 to FR-17), stage 4. Running them is stage 6."""

import threading

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import AuditLog, SplitRule, User
from app.services import split_rules
from tests.stage4_helpers import (
    Providers,
    activate,
    add_beneficiary,
    add_rule,
    add_wallet,
    approve_kyc,
    rule_body,
    user,
)

RULES = "/v1/split-rules"


@pytest.fixture
def ada(api: TestClient, outbox, providers: Providers) -> dict[str, str]:  # noqa: ANN001
    return user(api, outbox)


@pytest.fixture
def rent(api: TestClient, ada: dict) -> dict:
    return add_wallet(api, ada, "Rent")


# --- Create (drafts, before KYC) ---


def test_create_draft_before_kyc_shows_why_it_cannot_run(api: TestClient, ada: dict, rent: dict) -> None:
    rule = add_rule(api, ada, rent, percentage_bps=2500, priority=3)
    assert (rule["status"], rule["priority"], rule["operational"]) == ("draft", 3, False)
    assert rule["allocation"] == {
        "type": "percentage",
        "fixed_amount": None,
        "percentage_bps": 2500,
        "percentage": "25.00%",
        "description": "25.00% of each confirmed salary (rounded down to the kobo)",
    }
    assert rule["destination"]["type"] == "wallet" and rule["destination"]["name"] == "Rent"
    assert [b["code"] for b in rule["blockers"]] == ["profile_incomplete"]


def test_fixed_rule_to_a_beneficiary(api: TestClient, ada: dict) -> None:
    mum = add_beneficiary(api, ada)
    rule = add_rule(
        api,
        ada,
        mum,
        destination_type="beneficiary",
        allocation_type="fixed",
        fixed_amount_kobo=5_000_000,
        percentage_bps=None,
    )
    assert rule["allocation"]["fixed_amount"]["formatted"] == "₦50,000.00"
    assert rule["destination"]["account_number_masked"] == "******0031"
    assert rule["destination"]["account_name"] == "Forrest Green"


@pytest.mark.parametrize(
    "overrides",
    [
        {"allocation_type": "fixed"},  # fixed without an amount (percentage_bps still set)
        {"allocation_type": "fixed", "percentage_bps": None},
        {"percentage_bps": None},
        {"fixed_amount_kobo": 100},  # both values
        {"percentage_bps": 0},
        {"percentage_bps": 10001},
        {"percentage_bps": 25.5},  # floats are never accepted
        {"percentage_bps": "2500"},
        {"priority": 0},
        {"priority": 11},
        {"name": ""},
        {"destination_type": "bank"},
        {"status": "active"},  # can't create straight into active
    ],
)
def test_invalid_rules_are_rejected(api: TestClient, ada: dict, rent: dict, overrides: dict) -> None:
    assert api.post(RULES, json=rule_body(rent, **overrides), headers=ada).status_code == 422


def test_fixed_amount_must_be_positive_whole_kobo(api: TestClient, ada: dict, rent: dict) -> None:
    for amount in (0, -100, 1500.5):
        body = rule_body(rent, allocation_type="fixed", fixed_amount_kobo=amount, percentage_bps=None)
        assert api.post(RULES, json=body, headers=ada).status_code == 422, amount


def test_one_rule_per_destination(api: TestClient, ada: dict, rent: dict) -> None:
    first = add_rule(api, ada, rent)
    second = api.post(RULES, json=rule_body(rent, name="Another"), headers=ada)
    assert (second.status_code, second.json()["error"]["code"]) == (409, "destination_has_rule")
    assert second.json()["error"]["details"]["split_rule_id"] == first["id"]  # "reconfigure that rule"

    # After deleting the rule, the wallet can get a new one; the old one stays in history.
    assert api.delete(f"{RULES}/{first['id']}", headers=ada).status_code == 204
    add_rule(api, ada, rent, name="Replacement")


def test_concurrent_creates_for_one_destination_make_one_rule(api: TestClient, db: Session, ada: dict, rent: dict):
    barrier, codes = threading.Barrier(4), []

    def create() -> None:
        barrier.wait()
        codes.append(api.post(RULES, json=rule_body(rent), headers=ada).status_code)

    threads = [threading.Thread(target=create) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(codes) == [201, 409, 409, 409]
    assert db.scalar(select(func.count()).select_from(SplitRule)) == 1


def test_destination_must_exist_belong_to_you_and_not_be_deleted(
    api: TestClient,
    outbox,
    ada: dict,
    rent: dict,  # noqa: ANN001
) -> None:
    bola = user(api, outbox, "bola@example.com")
    stolen = api.post(RULES, json=rule_body(rent), headers=bola)  # Ada's wallet
    assert (stolen.status_code, stolen.json()["error"]["code"]) == (404, "destination_not_found")
    wrong_type = api.post(RULES, json=rule_body(rent, destination_type="beneficiary"), headers=ada)
    assert wrong_type.status_code == 404

    old = add_wallet(api, ada, "Old")
    assert api.delete(f"/v1/wallets/{old['id']}", headers=ada).status_code == 204
    deleted = api.post(RULES, json=rule_body(old), headers=ada)
    assert (deleted.status_code, deleted.json()["error"]["code"]) == (409, "destination_deleted")


# --- Activation (FR-16) ---


def test_activation_needs_kyc_then_works(api: TestClient, db: Session, ada: dict, rent: dict) -> None:
    rule = add_rule(api, ada, rent)
    blocked = activate(api, ada, rule["id"])
    assert (blocked.status_code, blocked.json()["error"]["code"]) == (403, "profile_incomplete")
    approve_kyc(db, status="pending_review")
    blocked = activate(api, ada, rule["id"])
    assert (blocked.status_code, blocked.json()["error"]["code"]) == (403, "kyc_required")
    assert api.get(f"{RULES}/{rule['id']}", headers=ada).json()["status"] == "draft"

    approve_kyc(db)
    active = activate(api, ada, rule["id"]).json()
    assert (active["status"], active["operational"], active["blockers"]) == ("active", True, [])
    assert active["activated_at"] is not None
    assert activate(api, ada, rule["id"]).status_code == 200  # activating twice is harmless
    assert db.scalar(select(func.count()).where(AuditLog.action == "split_rule.activated")) == 1


def test_activation_needs_explicit_confirmation(api: TestClient, db: Session, ada: dict, rent: dict) -> None:
    approve_kyc(db)
    rule = add_rule(api, ada, rent)
    for body in (None, {}, {"confirm": False}, {"confirm": "yes"}):
        response = api.post(f"{RULES}/{rule['id']}/activate", json=body, headers=ada)
        assert response.status_code == 422, body


def test_rule_paying_an_unverified_beneficiary_cannot_be_activated(
    api: TestClient, db: Session, ada: dict, providers: Providers
) -> None:
    approve_kyc(db)
    providers.resolver.down = True
    mum = add_beneficiary(api, ada)
    rule = add_rule(api, ada, mum, destination_type="beneficiary")
    assert [b["code"] for b in rule["blockers"]] == ["beneficiary_name_unverified"]
    refused = activate(api, ada, rule["id"])
    assert (refused.status_code, refused.json()["error"]["code"]) == (409, "beneficiary_name_unverified")

    providers.resolver.down = False
    api.post(f"/v1/beneficiaries/{mum['id']}/verify-name", headers=ada)
    assert activate(api, ada, rule["id"]).json()["status"] == "active"


def test_active_percentages_cannot_exceed_100_percent(api: TestClient, db: Session, ada: dict) -> None:
    approve_kyc(db)
    a = add_rule(api, ada, add_wallet(api, ada, "A"), percentage_bps=6000)
    b = add_rule(api, ada, add_wallet(api, ada, "B"), percentage_bps=5000)  # drafts may add up to more
    fixed = add_rule(
        api, ada, add_wallet(api, ada, "C"), allocation_type="fixed", fixed_amount_kobo=10_000_00, percentage_bps=None
    )
    assert activate(api, ada, a["id"]).status_code == 200
    refused = activate(api, ada, b["id"])
    assert (refused.status_code, refused.json()["error"]["code"]) == (409, "percentage_total_exceeded")
    assert refused.json()["error"]["details"] == {"active_total_bps": 6000, "this_rule_bps": 5000}
    assert activate(api, ada, fixed["id"]).status_code == 200  # fixed rules aren't part of the 100% check

    # Editing an ACTIVE rule above the cap is refused too; 40% fits exactly.
    assert api.patch(f"{RULES}/{b['id']}", json={"percentage_bps": 4000}, headers=ada).status_code == 200
    assert activate(api, ada, b["id"]).status_code == 200
    too_much = api.patch(f"{RULES}/{a['id']}", json={"percentage_bps": 6001}, headers=ada)
    assert (too_much.status_code, too_much.json()["error"]["code"]) == (409, "percentage_total_exceeded")
    assert api.get(f"{RULES}/{a['id']}", headers=ada).json()["allocation"]["percentage_bps"] == 6000


def test_concurrent_activations_respect_the_100_percent_cap(api: TestClient, db: Session, ada: dict) -> None:
    approve_kyc(db)
    rules = [add_rule(api, ada, add_wallet(api, ada, f"W{i}"), percentage_bps=6000) for i in range(3)]
    barrier, codes = threading.Barrier(3), []

    def go(rule_id: str) -> None:
        barrier.wait()
        codes.append(activate(api, ada, rule_id).status_code)

    threads = [threading.Thread(target=go, args=(r["id"],)) for r in rules]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(codes) == [200, 409, 409]
    assert db.scalar(select(func.count()).where(SplitRule.status == "active")) == 1


# --- Manage (FR-17) ---


def test_list_is_in_execution_order_with_filters_and_summary(api: TestClient, db: Session, ada: dict) -> None:
    approve_kyc(db)
    late = add_rule(api, ada, add_wallet(api, ada, "Late"), priority=5, percentage_bps=1000)
    first = add_rule(api, ada, add_wallet(api, ada, "First"), priority=1, percentage_bps=2000)
    tie_older = add_rule(api, ada, add_wallet(api, ada, "TieA"), priority=3, percentage_bps=500)
    tie_newer = add_rule(
        api,
        ada,
        add_wallet(api, ada, "TieB"),
        priority=3,
        allocation_type="fixed",
        fixed_amount_kobo=500_000,
        percentage_bps=None,
    )
    for rule in (late, first, tie_newer):
        activate(api, ada, rule["id"])

    listed = api.get(RULES, headers=ada).json()
    assert [r["id"] for r in listed["data"]] == [first["id"], tie_older["id"], tie_newer["id"], late["id"]]
    assert listed["summary"]["active_count"] == 3
    assert (listed["summary"]["active_percentage_bps"], listed["summary"]["active_percentage"]) == (3000, "30.00%")
    assert listed["summary"]["active_fixed_total"]["amount_kobo"] == 500_000

    drafts = api.get(f"{RULES}?status=draft", headers=ada).json()["data"]
    assert [r["id"] for r in drafts] == [tie_older["id"]]
    # The engine's view (stage 6): active only, same order.
    user_id = db.scalar(select(User.id))
    ordered = [str(r.id) for r in split_rules.active_rules_in_order(db, user_id)]
    assert ordered == [first["id"], tie_newer["id"], late["id"]]


def test_pause_and_resume(api: TestClient, db: Session, ada: dict, rent: dict) -> None:
    rule = add_rule(api, ada, rent)
    not_active = api.post(f"{RULES}/{rule['id']}/pause", headers=ada)
    assert (not_active.status_code, not_active.json()["error"]["code"]) == (409, "rule_not_active")
    approve_kyc(db)
    activate(api, ada, rule["id"])

    paused = api.post(f"{RULES}/{rule['id']}/pause", headers=ada).json()
    assert (paused["status"], paused["operational"]) == ("paused", False)
    assert activate(api, ada, rule["id"]).json()["error"]["code"] == "rule_paused"

    # KYC needs redoing: pausing is still allowed, resuming is not.
    approve_kyc(db, status="reverification_required")
    blocked = api.post(f"{RULES}/{rule['id']}/resume", headers=ada)
    assert (blocked.status_code, blocked.json()["error"]["code"]) == (403, "kyc_required")
    approve_kyc(db)
    assert api.post(f"{RULES}/{rule['id']}/resume", headers=ada).json()["status"] == "active"


def test_active_rule_shows_blockers_when_kyc_lapses(api: TestClient, db: Session, ada: dict, rent: dict) -> None:
    """FR-17: a rule that can't run must not look fully operational."""
    approve_kyc(db)
    rule = add_rule(api, ada, rent)
    activate(api, ada, rule["id"])
    approve_kyc(db, status="reverification_required")
    shown = api.get(f"{RULES}/{rule['id']}", headers=ada).json()
    assert (shown["status"], shown["operational"]) == ("active", False)
    assert [b["code"] for b in shown["blockers"]] == ["kyc_required"]


def test_edit_allocation_priority_and_name(api: TestClient, ada: dict, rent: dict) -> None:
    rule = add_rule(api, ada, rent)
    body = api.patch(
        f"{RULES}/{rule['id']}",
        json={"allocation_type": "fixed", "fixed_amount_kobo": 2_500_000, "priority": 2, "name": "Rent money"},
        headers=ada,
    ).json()
    assert (body["allocation"]["type"], body["allocation"]["fixed_amount"]["amount_kobo"]) == ("fixed", 2_500_000)
    assert (body["priority"], body["name"]) == (2, "Rent money")
    assert body["allocation"]["percentage_bps"] is None

    missing = api.patch(f"{RULES}/{rule['id']}", json={"allocation_type": "percentage"}, headers=ada)
    assert (missing.status_code, missing.json()["error"]["code"]) == (422, "allocation_value_required")
    mismatch = api.patch(f"{RULES}/{rule['id']}", json={"percentage_bps": 100}, headers=ada)  # still fixed
    assert (mismatch.status_code, mismatch.json()["error"]["code"]) == (422, "allocation_mismatch")
    moved = api.patch(f"{RULES}/{rule['id']}", json={"destination_id": rent["id"]}, headers=ada)
    assert moved.status_code == 422  # the destination can't be changed


def test_delete_keeps_history(api: TestClient, db: Session, ada: dict, rent: dict) -> None:
    rule = add_rule(api, ada, rent)
    assert api.delete(f"{RULES}/{rule['id']}", headers=ada).status_code == 204
    assert api.get(RULES, headers=ada).json()["data"] == []
    archived = api.get(f"{RULES}?include_deleted=true", headers=ada).json()["data"]
    assert [r["status"] for r in archived] == ["deleted"]
    assert api.get(f"{RULES}/{rule['id']}", headers=ada).json()["status"] == "deleted"
    edit = api.patch(f"{RULES}/{rule['id']}", json={"name": "x"}, headers=ada)
    assert (edit.status_code, edit.json()["error"]["code"]) == (409, "rule_deleted")
    assert db.scalar(select(func.count()).select_from(SplitRule)) == 1  # row kept


def test_wallet_shows_its_rule_and_cannot_be_deleted_while_ruled(api: TestClient, ada: dict, rent: dict) -> None:
    rule = add_rule(api, ada, rent)
    assert api.get(f"/v1/wallets/{rent['id']}", headers=ada).json()["split_rule_id"] == rule["id"]
    refused = api.delete(f"/v1/wallets/{rent['id']}", headers=ada)
    assert (refused.status_code, refused.json()["error"]["code"]) == (409, "destination_has_rule")
    api.delete(f"{RULES}/{rule['id']}", headers=ada)
    assert api.get(f"/v1/wallets/{rent['id']}", headers=ada).json()["split_rule_id"] is None
    assert api.delete(f"/v1/wallets/{rent['id']}", headers=ada).status_code == 204


# --- Access control ---


def test_user_b_cannot_see_or_change_user_a_rules(api: TestClient, outbox, db: Session, ada: dict, rent: dict):  # noqa: ANN001
    rule = add_rule(api, ada, rent)
    bola = user(api, outbox, "bola@example.com")
    approve_kyc(db, "bola@example.com")
    url = f"{RULES}/{rule['id']}"
    assert api.get(url, headers=bola).status_code == 404
    assert api.patch(url, json={"priority": 9}, headers=bola).status_code == 404
    assert activate(api, bola, rule["id"]).status_code == 404
    assert api.post(f"{url}/pause", headers=bola).status_code == 404
    assert api.post(f"{url}/resume", headers=bola).status_code == 404
    assert api.delete(url, headers=bola).status_code == 404
    assert api.get(RULES, headers=bola).json()["data"] == []
    assert api.get(url, headers=ada).json()["status"] == "draft"


def test_rule_endpoints_need_a_customer_token(api: TestClient, providers: Providers) -> None:
    assert api.get(RULES).status_code == 401
    assert api.post(RULES, json={}).status_code == 401
