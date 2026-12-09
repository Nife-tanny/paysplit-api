"""FR-09 / FR-10 wallets through the HTTP API, including FR-26 access control."""

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AuditLog, User, Wallet
from app.providers.email import InMemoryEmailSender
from app.services import auth, ledger
from app.services.ledger import AccountClosed
from app.services.wallets import MAX_ACTIVE_WALLETS
from tests.helpers import PASSWORD, bearer, signed_in_user

RENT = {"name": "Rent", "category": "rent", "target_amount_kobo": 120_000_000, "description": "Yearly rent"}


@pytest.fixture
def ada(api: TestClient, outbox: InMemoryEmailSender) -> dict[str, str]:
    return signed_in_user(api, outbox, "ada@example.com")


@pytest.fixture
def bola(api: TestClient, outbox: InMemoryEmailSender) -> dict[str, str]:
    return signed_in_user(api, outbox, "bola@example.com")


def create(api: TestClient, headers: dict[str, str], **overrides: object) -> dict:
    response = api.post("/v1/wallets", json={**RENT, **overrides}, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def fund(db: Session, wallet_id: str, amount_kobo: int, salary_kobo: int = 1_000_000_000) -> None:
    """Put money in a wallet the way the split engine will: salary receipt, then allocation."""
    wallet = db.get(Wallet, uuid.UUID(wallet_id))
    ledger.record_salary_receipt(
        db, user_id=wallet.user_id, amount_kobo=salary_kobo, reference=f"salary:{uuid.uuid4()}"
    )
    ledger.allocate_to_wallet(db, wallet=wallet, amount_kobo=amount_kobo, reference=f"split:{uuid.uuid4()}")
    db.commit()


# --- Create -------------------------------------------------------------------------------


def test_create_wallet_starts_at_zero_with_target_progress(api: TestClient, ada: dict, db: Session) -> None:
    body = create(api, ada)
    assert body["name"] == "Rent" and body["category"] == "rent" and body["status"] == "active"
    assert body["balance"] == {"amount_kobo": 0, "currency": "NGN", "formatted": "₦0.00"}
    assert body["target"]["target"]["formatted"] == "₦1,200,000.00"
    assert body["target"]["progress_percent"] == 0 and body["target"]["reached"] is False
    assert body["total_allocated"]["amount_kobo"] == 0 and body["pending"]["amount_kobo"] == 0
    assert body["split_rule_id"] is None
    # The wallet has its own ledger account, created with it.
    assert ledger.get_wallet_account(db, uuid.UUID(body["id"])).type == "user_wallet"
    assert db.scalar(select(AuditLog.action).where(AuditLog.target_id == uuid.UUID(body["id"]))) == "wallet.created"


def test_target_is_optional(api: TestClient, ada: dict) -> None:
    body = create(api, ada, target_amount_kobo=None, description=None)
    assert body["target"] is None and body["description"] is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"name": ""},
        {"name": "   "},
        {"name": "x" * 61},
        {"category": "yacht"},
        {"target_amount_kobo": 0},
        {"target_amount_kobo": -100},
        {"target_amount_kobo": 1500.5},
        {"target_amount_kobo": 1500.0},
        {"target_amount_kobo": "150000"},
        {"target_amount_kobo": True},
        {"target_amount_kobo": 10_000_000_000_001},
        {"balance": 1_000_000},
        {"user_id": str(uuid.uuid4())},
    ],
    ids=lambda o: next(iter(o)) + "=" + repr(next(iter(o.values())))[:12],
)
def test_invalid_wallet_input_is_rejected(api: TestClient, ada: dict, overrides: dict) -> None:
    response = api.post("/v1/wallets", json={**RENT, **overrides}, headers=ada)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_missing_required_fields_are_rejected(api: TestClient, ada: dict) -> None:
    response = api.post("/v1/wallets", json={"target_amount_kobo": 1000}, headers=ada)
    assert response.status_code == 422
    fields = {d["field"] for d in response.json()["error"]["details"]}
    assert {"body.name", "body.category"} <= fields


def test_wallet_names_are_unique_per_user_ignoring_case(api: TestClient, ada: dict, bola: dict) -> None:
    create(api, ada)
    duplicate = api.post("/v1/wallets", json={**RENT, "name": "  rENT "}, headers=ada)
    assert duplicate.status_code == 409 and duplicate.json()["error"]["code"] == "wallet_name_taken"
    create(api, bola)  # another user may use the same name


def test_active_wallet_limit(api: TestClient, ada: dict) -> None:
    for i in range(MAX_ACTIVE_WALLETS):
        create(api, ada, name=f"W{i}")
    response = api.post("/v1/wallets", json={**RENT, "name": "One too many"}, headers=ada)
    assert response.status_code == 409 and response.json()["error"]["code"] == "wallet_limit_reached"


def test_categories_endpoint_lists_the_prd_categories(api: TestClient, ada: dict) -> None:
    response = api.get("/v1/wallets/categories", headers=ada)
    assert response.json()["data"] == [
        "savings",
        "emergency",
        "rent",
        "bills",
        "education",
        "travel",
        "investment",
        "other",
    ]


# --- Read ---------------------------------------------------------------------------------


def test_detail_balance_and_totals_come_from_the_ledger(api: TestClient, ada: dict, db: Session) -> None:
    wallet = create(api, ada, target_amount_kobo=1_000_000)
    fund(db, wallet["id"], 333_333)

    body = api.get(f"/v1/wallets/{wallet['id']}", headers=ada).json()
    assert body["balance"]["amount_kobo"] == 333_333
    assert body["balance"]["formatted"] == "₦3,333.33"
    assert body["total_allocated"]["amount_kobo"] == 333_333
    assert body["target"]["progress_percent"] == 33  # 33.3333% rounded down
    assert body["target"]["remaining"]["amount_kobo"] == 666_667


def test_target_progress_caps_at_100_percent(api: TestClient, ada: dict, db: Session) -> None:
    wallet = create(api, ada, target_amount_kobo=1_000)
    fund(db, wallet["id"], 2_500)
    target = api.get(f"/v1/wallets/{wallet['id']}", headers=ada).json()["target"]
    assert target["progress_percent"] == 100 and target["reached"] is True
    assert target["remaining"]["amount_kobo"] == 0


def test_list_is_paginated_filterable_and_only_shows_my_wallets(
    api: TestClient, ada: dict, bola: dict, db: Session
) -> None:
    for i, category in enumerate(["rent", "savings", "rent", "travel", "rent"]):
        create(api, ada, name=f"Ada {i}", category=category)
    create(api, bola, name="Bola's")
    first = create(api, ada, name="Funded", category="bills")
    fund(db, first["id"], 5_000)

    page = api.get("/v1/wallets", params={"limit": 2, "offset": 0}, headers=ada).json()
    assert page["pagination"] == {"limit": 2, "offset": 0, "total": 6}
    assert [w["name"] for w in page["data"]] == ["Ada 0", "Ada 1"]
    page3 = api.get("/v1/wallets", params={"limit": 2, "offset": 4}, headers=ada).json()
    assert [w["name"] for w in page3["data"]] == ["Ada 4", "Funded"]
    assert page3["data"][1]["balance"]["amount_kobo"] == 5_000

    rent = api.get("/v1/wallets", params={"category": "rent"}, headers=ada).json()
    assert rent["pagination"]["total"] == 3

    assert api.get("/v1/wallets", params={"limit": 101}, headers=ada).status_code == 422
    assert api.get("/v1/wallets", params={"offset": -1}, headers=ada).status_code == 422
    assert api.get("/v1/wallets", params={"category": "yacht"}, headers=ada).status_code == 422


def test_activity_lists_ledger_lines_newest_first(api: TestClient, ada: dict, db: Session) -> None:
    wallet = create(api, ada)
    fund(db, wallet["id"], 4_000)
    model = db.get(Wallet, uuid.UUID(wallet["id"]))
    ledger.move_wallet_to_salary(db, wallet=model, amount_kobo=1_500, reference="move:1")
    db.commit()

    body = api.get(f"/v1/wallets/{wallet['id']}/activity", headers=ada).json()
    assert body["pagination"]["total"] == 2
    assert [(i["kind"], i["direction"], i["amount"]["amount_kobo"]) for i in body["data"]] == [
        ("wallet_to_salary", "out", 1_500),
        ("wallet_allocation", "in", 4_000),
    ]
    detail = api.get(f"/v1/wallets/{wallet['id']}", headers=ada).json()
    assert detail["balance"]["amount_kobo"] == 2_500
    assert detail["total_moved_to_salary"]["amount_kobo"] == 1_500


# --- Update -------------------------------------------------------------------------------


def test_patch_changes_only_sent_fields_and_null_removes_target(api: TestClient, ada: dict, db: Session) -> None:
    wallet = create(api, ada)
    url = f"/v1/wallets/{wallet['id']}"

    renamed = api.patch(url, json={"name": "House rent"}, headers=ada).json()
    assert renamed["name"] == "House rent"
    assert renamed["target"]["target"]["amount_kobo"] == RENT["target_amount_kobo"]  # untouched
    assert renamed["description"] == "Yearly rent"

    no_target = api.patch(url, json={"target_amount_kobo": None}, headers=ada).json()
    assert no_target["target"] is None

    ignored = api.patch(url, json={"name": None, "category": None}, headers=ada)
    assert ignored.status_code == 200 and ignored.json()["name"] == "House rent"

    actions = db.scalars(select(AuditLog.details).where(AuditLog.action == "wallet.updated")).all()
    assert [a["fields"] for a in actions] == [["name"], ["target_amount_kobo"]]


def test_patch_validation_and_name_clash(api: TestClient, ada: dict) -> None:
    wallet = create(api, ada)
    create(api, ada, name="Holiday", category="travel")
    url = f"/v1/wallets/{wallet['id']}"
    assert api.patch(url, json={"target_amount_kobo": 10.5}, headers=ada).status_code == 422
    assert api.patch(url, json={"currency": "USD"}, headers=ada).status_code == 422
    clash = api.patch(url, json={"name": "holiday"}, headers=ada)
    assert clash.status_code == 409 and clash.json()["error"]["code"] == "wallet_name_taken"
    # Renaming to its own name in a different case is fine.
    assert api.patch(url, json={"name": "RENT"}, headers=ada).status_code == 200


# --- Delete -------------------------------------------------------------------------------


def test_empty_wallet_is_archived_and_its_history_kept(api: TestClient, ada: dict, db: Session) -> None:
    wallet = create(api, ada)
    fund(db, wallet["id"], 2_000)
    model = db.get(Wallet, uuid.UUID(wallet["id"]))
    ledger.move_wallet_to_salary(db, wallet=model, amount_kobo=2_000, reference="move:all")
    db.commit()
    url = f"/v1/wallets/{wallet['id']}"

    assert api.delete(url, headers=ada).status_code == 204
    assert api.delete(url, headers=ada).status_code == 204  # deleting twice is harmless

    detail = api.get(url, headers=ada).json()
    assert detail["status"] == "deleted" and detail["deleted_at"] is not None
    assert detail["total_allocated"]["amount_kobo"] == 2_000  # history still adds up
    assert api.get(f"{url}/activity", headers=ada).json()["pagination"]["total"] == 2
    assert api.get("/v1/wallets", headers=ada).json()["pagination"]["total"] == 0
    assert api.get("/v1/wallets", params={"include_deleted": True}, headers=ada).json()["pagination"]["total"] == 1
    assert api.patch(url, json={"name": "x"}, headers=ada).status_code == 409

    # The closed account accepts no more money.
    db.expire_all()
    with pytest.raises(AccountClosed):
        ledger.allocate_to_wallet(db, wallet=db.get(Wallet, model.id), amount_kobo=1, reference="split:late")
    db.rollback()
    # The name can be used again for a new wallet.
    create(api, ada)
    actions = db.scalars(select(AuditLog.action).where(AuditLog.action.like("wallet.delete%"))).all()
    assert actions == ["wallet.deleted"]


def test_wallet_with_money_cannot_be_deleted(api: TestClient, ada: dict, db: Session) -> None:
    wallet = create(api, ada)
    fund(db, wallet["id"], 1)
    response = api.delete(f"/v1/wallets/{wallet['id']}", headers=ada)
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "wallet_not_empty"
    assert error["details"] == {"balance_kobo": 1, "currency": "NGN"}
    assert api.get(f"/v1/wallets/{wallet['id']}", headers=ada).json()["status"] == "active"
    assert db.scalar(select(AuditLog.action).where(AuditLog.action == "wallet.delete_refused")) is not None


# --- Access control (FR-26) ---------------------------------------------------------------


def wallet_requests(wallet_id: str) -> list[tuple[str, str, dict | None]]:
    url = f"/v1/wallets/{wallet_id}"
    return [
        ("GET", url, None),
        ("PATCH", url, {"name": "Stolen"}),
        ("DELETE", url, None),
        ("GET", f"{url}/activity", None),
    ]


def test_another_user_cannot_see_or_touch_my_wallet(api: TestClient, ada: dict, bola: dict, db: Session) -> None:
    wallet = create(api, ada)
    for method, url, body in wallet_requests(wallet["id"]):
        response = api.request(method, url, json=body, headers=bola)
        # 404, not 403: Bola can't even learn that this wallet id exists.
        assert response.status_code == 404, (method, url)
    assert api.get("/v1/wallets", headers=bola).json()["data"] == []
    still = api.get(f"/v1/wallets/{wallet['id']}", headers=ada).json()
    assert still["name"] == "Rent" and still["status"] == "active"


def test_unknown_or_malformed_wallet_id(api: TestClient, ada: dict) -> None:
    assert api.get(f"/v1/wallets/{uuid.uuid4()}", headers=ada).status_code == 404
    assert api.get("/v1/wallets/not-a-uuid", headers=ada).status_code == 422


def test_wallet_endpoints_require_sign_in(api: TestClient, ada: dict) -> None:
    wallet = create(api, ada)
    requests = [("GET", "/v1/wallets", None), ("POST", "/v1/wallets", RENT), ("GET", "/v1/wallets/categories", None)]
    for method, url, body in requests + wallet_requests(wallet["id"]):
        assert api.request(method, url, json=body).status_code == 401, (method, url)
        bad = api.request(method, url, json=body, headers={"Authorization": "Bearer nonsense"})
        assert bad.status_code == 401, (method, url)


def test_admin_tokens_are_refused_on_customer_wallet_endpoints(api: TestClient, db: Session) -> None:
    auth.create_admin(db, email="ops@example.com", password=PASSWORD, first_name="O", last_name="A")
    tokens = api.post("/v1/admin/auth/login", json={"email": "ops@example.com", "password": PASSWORD}).json()
    assert api.get("/v1/wallets", headers=bearer(tokens)).status_code == 403


def test_signed_out_session_cannot_use_wallets(api: TestClient, ada: dict) -> None:
    assert api.post("/v1/auth/logout", headers=ada).status_code == 204
    assert api.get("/v1/wallets", headers=ada).status_code == 401


def test_wallets_are_allowed_before_kyc(api: TestClient, ada: dict, db: Session) -> None:
    """FR-06: wallet configuration is allowed after email verification, before KYC approval.
    (KYC arrives in stage 3; this guards against blocking wallets by mistake later.)"""
    assert db.scalar(select(User.email_verified_at)) is not None
    create(api, ada)
