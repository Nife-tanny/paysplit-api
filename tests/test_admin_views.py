"""Admin views (FR-30 to FR-33), stage 10."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AuditLog, User
from app.services.salary_date import today_in_lagos
from tests import test_splits
from tests.helpers import signed_in_user
from tests.salary_helpers import admin_headers
from tests.stage4_helpers import FLW_HASH, Providers, add_beneficiary, add_wallet, approve_kyc
from tests.test_splits import NAIRA, active_rule, fixed, pay

ada = test_splits.ada
ready = test_splits.ready

SALARY = 200_000 * NAIRA
ADMIN = "/v1/admin"


@pytest.fixture(autouse=True)
def flw_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FLUTTERWAVE_SECRET_HASH", FLW_HASH)


def user_id(db: Session, email: str = "ada@example.com") -> str:
    value = str(db.scalar(select(User.id).where(User.email == email)))
    db.rollback()
    return value


@pytest.fixture
def platform(api: TestClient, db: Session, ready: dict, providers: Providers, outbox) -> dict:  # noqa: ANN001
    """Ada: verified, salary account, Rent ₦100k + Mum 25%, one live salary and one admin test pay-in.
    Bola: signed up, not verified. Chidi: verified but no salary account."""
    rent = add_wallet(api, ready, "Rent")
    mum = add_beneficiary(api, ready)
    active_rule(api, ready, rent, **fixed(100_000 * NAIRA), priority=1)
    active_rule(api, ready, mum, destination_type="beneficiary", percentage_bps=2500, priority=2)
    pay(api, db, providers, SALARY)  # live: through the salary account webhook
    admin = admin_headers(api, db)
    started = api.post(
        f"{ADMIN}/salary-payins",
        json={"user_id": user_id(db), "amount_kobo": 50_000 * NAIRA},
        headers={**admin, "Idempotency-Key": "admin-view-0001"},
    ).json()
    assert api.post(f"{ADMIN}/salary-payins/{started['id']}/check", headers=admin).json()["status"] == "confirmed"
    bola = signed_in_user(api, outbox, "bola@example.com")
    signed_in_user(api, outbox, "chidi@example.com")
    approve_kyc(db, "chidi@example.com")
    return {"admin": admin, "ada": ready, "bola": bola, "rent": rent, "mum": mum, "test_payin": started["id"]}


def test_admin_views_need_an_admin_token(api: TestClient, db: Session, platform: dict) -> None:
    ada_id = user_id(db)
    paths = [
        "/dashboard",
        "/users",
        f"/users/{ada_id}",
        f"/users/{ada_id}/payin-preview",
        "/salary-transactions",
        f"/salary-transactions/{platform['test_payin']}",
    ]
    for path in paths:
        assert api.get(ADMIN + path).status_code == 401
        assert api.get(ADMIN + path, headers=platform["ada"]).status_code in (401, 403), path
    assert api.patch(f"{ADMIN}/me", json={"first_name": "X"}, headers=platform["ada"]).status_code in (401, 403)


def test_platform_numbers_keep_test_payins_apart_from_live_salary(api: TestClient, db: Session, platform: dict) -> None:
    stats = api.get(f"{ADMIN}/dashboard", headers=platform["admin"]).json()
    assert (stats["total_users"], stats["verified_users"], stats["unverified_users"]) == (3, 2, 1)
    assert stats["users_with_salary_account"] == 1 and stats["eligible_for_payin"] == 1
    assert stats["live_salary_confirmed"]["amount_kobo"] == SALARY and stats["live_salary_payments"] == 1
    assert stats["test_payins_confirmed"]["amount_kobo"] == 50_000 * NAIRA and stats["test_payins"] == 1
    assert sum(stats["split_runs_by_status"].values()) == 2
    assert stats["transfers_by_status"] == {"pending": 2}


def test_user_list_search_filters_and_payin_eligibility(api: TestClient, db: Session, platform: dict) -> None:
    admin = platform["admin"]
    listed = api.get(f"{ADMIN}/users", headers=admin).json()
    assert listed["pagination"]["total"] == 3
    rows = {u["email"]: u for u in listed["data"]}
    assert rows["ada@example.com"]["eligible_for_payin"] is True
    assert (rows["bola@example.com"]["ineligible_reason"], rows["bola@example.com"]["kyc_status"]) == (
        "not_verified",
        "not_started",
    )
    assert rows["chidi@example.com"]["ineligible_reason"] == "no_salary_account"
    assert rows["chidi@example.com"]["ineligible_message"]

    assert [u["email"] for u in api.get(f"{ADMIN}/users?q=bola", headers=admin).json()["data"]] == ["bola@example.com"]
    assert api.get(f"{ADMIN}/users?kyc_status=approved", headers=admin).json()["pagination"]["total"] == 2
    eligible = api.get(f"{ADMIN}/users?eligible_for_payin=true", headers=admin).json()["data"]
    assert [u["email"] for u in eligible] == ["ada@example.com"]
    assert api.get(f"{ADMIN}/users?eligible_for_payin=false", headers=admin).json()["pagination"]["total"] == 2
    assert api.get(f"{ADMIN}/users?q=%25", headers=admin).status_code == 422  # too short


def test_user_detail_shows_destinations_with_rules_and_results_masked_and_audited(
    api: TestClient, db: Session, platform: dict
) -> None:
    ada_id = user_id(db)
    detail = api.get(f"{ADMIN}/users/{ada_id}", headers=platform["admin"]).json()
    assert detail["kyc_status"] == "approved" and detail["eligible_for_payin"] is True
    assert detail["phone_masked"].count("*") >= 3
    assert detail["salary_account"]["account_number_masked"].startswith("******")
    assert len(detail["salary_payments"]) == 2 and len(detail["split_executions"]) == 2
    by_name = {d["name"]: d for d in detail["destinations"]}
    rent, mum = by_name["Rent"], by_name["Mum"]
    assert rent["balance"]["amount_kobo"] == 100_000 * NAIRA  # only the first salary could fund Rent in full
    assert rent["rule"]["allocation"]["type"] == "fixed" and rent["rule"]["priority"] == 1
    statuses = sorted(r["status"] for r in rent["recent_runs"])
    assert statuses == ["skipped", "successful"]  # the ₦50k test pay-in couldn't fund ₦100k: skipped, never partial
    skipped = next(r for r in rent["recent_runs"] if r["status"] == "skipped")
    assert skipped["skip_reason"] == "insufficient_funds"
    assert mum["detail"].endswith("******0031") and mum["rule"]["allocation"]["percentage_bps"] == 2500
    assert {r["transfer_status"] for r in mum["recent_runs"]} == {"pending"}
    text = str(detail)
    assert "0690000031" not in text and "12345678901" not in text

    actions = list(db.scalars(select(AuditLog).where(AuditLog.action == "admin.user_viewed")).all())
    db.rollback()
    assert len(actions) == 1 and str(actions[0].target_id) == ada_id
    assert api.get(f"{ADMIN}/users/00000000-0000-0000-0000-000000000000", headers=platform["admin"]).status_code == 404


def test_payin_preview_uses_the_same_planner_as_the_real_split(api: TestClient, db: Session, platform: dict) -> None:
    preview = api.get(
        f"{ADMIN}/users/{user_id(db)}/payin-preview?amount_kobo={SALARY}", headers=platform["admin"]
    ).json()
    assert preview["eligible"] is True and [r["priority"] for r in preview["active_rules"]] == [1, 2]
    planned = [
        (a["destination"]["name"], a["status"], a["allocated"]["amount_kobo"]) for a in preview["planned_allocations"]
    ]
    # Identical to what the real ₦200k salary did (Rent ₦100k, Mum 25% = ₦50k, ₦50k left).
    assert planned == [("Rent", "successful", 100_000 * NAIRA), ("Mum", "pending", 50_000 * NAIRA)]
    assert preview["planned_remaining"]["amount_kobo"] == 50_000 * NAIRA
    real = api.get("/v1/splits?trigger=automatic", headers=platform["ada"]).json()["data"]
    first = min(real, key=lambda e: e["created_at"])
    assert first["remaining"]["amount_kobo"] == preview["planned_remaining"]["amount_kobo"]

    bola = api.get(f"{ADMIN}/users/{user_id(db, 'bola@example.com')}/payin-preview", headers=platform["admin"]).json()
    assert (bola["eligible"], bola["ineligible_reason"]) == (False, "not_verified")
    assert bola["planned_allocations"] == [] and bola["payin_limit"]["amount_kobo"] == 0


def test_salary_transactions_filters_and_detail(api: TestClient, db: Session, platform: dict) -> None:
    admin = platform["admin"]
    listed = api.get(f"{ADMIN}/salary-transactions", headers=admin).json()
    assert listed["pagination"]["total"] == 2
    assert {t["test_payin"] for t in listed["data"]} == {True, False}
    assert all(t["user_email"] == "ada@example.com" and t["split_status"] for t in listed["data"])
    tests = api.get(f"{ADMIN}/salary-transactions?source=admin_payin", headers=admin).json()["data"]
    assert [t["id"] for t in tests] == [platform["test_payin"]]
    assert api.get(f"{ADMIN}/salary-transactions?status=failed", headers=admin).json()["pagination"]["total"] == 0
    today = today_in_lagos()
    assert (
        api.get(f"{ADMIN}/salary-transactions?from={today}&to={today}", headers=admin).json()["pagination"]["total"]
        == 2
    )
    assert api.get(f"{ADMIN}/salary-transactions?q=bola", headers=admin).json()["pagination"]["total"] == 0
    assert api.get(f"{ADMIN}/salary-transactions?q=ada@", headers=admin).json()["pagination"]["total"] == 2

    detail = api.get(f"{ADMIN}/salary-transactions/{platform['test_payin']}", headers=admin).json()
    assert detail["started_by_admin"] == "ops@example.com" and detail["test_payin"] is True
    assert detail["provider_transaction_id"]
    rows = [(a["destination"]["name"], a["status"], a["skip_reason"]) for a in detail["allocations"]]
    assert rows == [("Rent", "skipped", "insufficient_funds"), ("Mum", "pending", None)]
    assert detail["split"]["remaining"]["amount_kobo"] == 50_000 * NAIRA - 12_500 * NAIRA
    missing = api.get(f"{ADMIN}/salary-transactions/00000000-0000-0000-0000-000000000000", headers=admin)
    assert missing.status_code == 404


def test_admin_can_edit_their_profile_and_it_is_audited(api: TestClient, db: Session, platform: dict) -> None:
    admin = platform["admin"]
    updated = api.patch(f"{ADMIN}/me", json={"first_name": "Tolu", "phone": "08031234567"}, headers=admin).json()
    assert (updated["first_name"], updated["last_name"], updated["phone"]) == ("Tolu", "Admin", "+2348031234567")
    assert api.get(f"{ADMIN}/me", headers=admin).json()["first_name"] == "Tolu"
    bad = api.patch(f"{ADMIN}/me", json={"phone": "12"}, headers=admin)
    assert bad.status_code == 422
    assert api.patch(f"{ADMIN}/me", json={"email": "x@y.z"}, headers=admin).status_code == 422  # not editable here
    assert api.patch(f"{ADMIN}/me", json={"first_name": None}, headers=admin).json()["first_name"] == "Tolu"
    entry = db.scalars(select(AuditLog).where(AuditLog.action == "admin.profile_updated")).one()
    db.rollback()
    assert entry.details == {"fields": ["first_name", "phone"]}  # field names only, never the values
    assert api.patch(f"{ADMIN}/me", json={"phone": ""}, headers=admin).json()["phone"] is None
