"""Split engine, Run Now, split history and Move to Salary Account (FR-11, FR-18 to FR-20), stage 6."""

import threading

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import SalaryAccount, SalaryPayment, SplitExecution, User
from app.services import ledger, splits
from tests.salary_helpers import admin_headers, approve_with_identity, flw_webhook
from tests.stage4_helpers import Providers, activate, add_beneficiary, add_rule, add_wallet, approve_kyc, user

NAIRA = 100
SPLITS = "/v1/splits"


@pytest.fixture
def ada(api: TestClient, outbox, providers: Providers, fake_kyc) -> dict[str, str]:  # noqa: ANN001
    return user(api, outbox)


@pytest.fixture
def ready(api: TestClient, db: Session, ada: dict, fake_kyc) -> dict:  # noqa: ANN001
    """Ada is verified and has an active salary account."""
    approve_with_identity(db, fake_kyc)
    assert api.post("/v1/salary-account", headers=ada).json()["status"] == "active"
    return ada


def fixed(amount_kobo: int) -> dict:
    return {"allocation_type": "fixed", "fixed_amount_kobo": amount_kobo, "percentage_bps": None}


def active_rule(api: TestClient, headers: dict, destination: dict, **overrides: object) -> dict:
    created = add_rule(api, headers, destination, **overrides)
    assert activate(api, headers, created["id"]).status_code == 200
    return created


@pytest.fixture
def worked_example(api: TestClient, ready: dict) -> dict:
    """The FR-19 example: Rent ₦100k, Mum 25%, Car ₦120k, Emergency 10%."""
    rent, car, emergency = (add_wallet(api, ready, name) for name in ("Rent", "Car", "Emergency"))
    mum = add_beneficiary(api, ready)
    active_rule(api, ready, rent, **fixed(100_000 * NAIRA), priority=1)
    active_rule(api, ready, mum, destination_type="beneficiary", percentage_bps=2500, priority=2)
    active_rule(api, ready, car, **fixed(120_000 * NAIRA), priority=3)
    active_rule(api, ready, emergency, percentage_bps=1000, priority=4)
    return {"rent": rent, "car": car, "emergency": emergency, "mum": mum}


def pay(api: TestClient, db: Session, providers: Providers, amount_kobo: int) -> str:
    """Salary arrives in Ada's salary account and Flutterwave notifies us. Returns the transaction id."""
    reference = db.scalar(select(SalaryAccount.reference))
    db.rollback()
    txn = providers.payments.add_payin(reference, amount_kobo)
    assert flw_webhook(api, txn, reference).json()["outcome"] == "credited"
    return txn


def balance_of(db: Session, *, wallet_id: str | None = None, email: str = "ada@example.com") -> int:
    try:
        if wallet_id is not None:
            return ledger.balance(db, ledger.get_wallet_account(db, wallet_id).id)
        user_id = db.scalar(select(User.id).where(User.email == email))
        return ledger.balance(db, ledger.get_salary_account(db, user_id).id)
    finally:
        db.rollback()  # never leave a transaction open that the API's requests would wait on


def executions(db: Session) -> list[SplitExecution]:
    rows = list(db.scalars(select(SplitExecution).order_by(SplitExecution.created_at)).all())
    db.rollback()
    return rows


def preview(api: TestClient, headers: dict) -> dict:
    response = api.post(f"{SPLITS}/run-now/preview", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def run_now(api: TestClient, headers: dict, token: str, key: str = "run-now-0001"):  # noqa: ANN201
    return api.post(
        f"{SPLITS}/run-now",
        json={"preview_token": token, "confirm": True},
        headers={**headers, "Idempotency-Key": key},
    )


# --- Automatic split ------------------------------------------------------------------


def test_confirmed_salary_runs_the_rules_once_in_priority_order(
    api: TestClient, db: Session, ready: dict, worked_example: dict, providers: Providers
) -> None:
    pay(api, db, providers, 250_000 * NAIRA)

    listed = api.get(SPLITS, headers=ready).json()
    assert listed["pagination"]["total"] == 1
    run = listed["data"][0]
    assert (run["trigger"], run["status"], run["status_label"]) == ("automatic", "pending", "Pending")
    assert run["allocated_to_wallets"]["amount_kobo"] == 125_000 * NAIRA
    assert run["allocated_to_beneficiaries"]["amount_kobo"] == 62_500 * NAIRA
    assert run["remaining"]["amount_kobo"] == 62_500 * NAIRA

    detail = api.get(f"{SPLITS}/{run['id']}", headers=ready).json()
    rows = [(a["destination"]["name"], a["status"], a["allocated"]["amount_kobo"]) for a in detail["allocations"]]
    assert rows == [
        ("Rent", "successful", 100_000 * NAIRA),
        ("Mum", "pending", 62_500 * NAIRA),
        ("Car", "skipped", 0),
        ("Emergency", "successful", 25_000 * NAIRA),
    ]
    car = detail["allocations"][2]
    assert car["status_label"] == "Skipped — Insufficient Funds"
    assert (car["requested"]["amount_kobo"], car["available_before"]["amount_kobo"]) == (
        120_000 * NAIRA,
        87_500 * NAIRA,
    )

    # The ledger agrees with the run, and still balances.
    assert balance_of(db, wallet_id=worked_example["rent"]["id"]) == 100_000 * NAIRA
    assert balance_of(db, wallet_id=worked_example["car"]["id"]) == 0
    assert balance_of(db) == 62_500 * NAIRA
    report = ledger.check_integrity(db)
    assert report.ok


def test_duplicate_and_concurrent_webhooks_split_once(
    api: TestClient, db: Session, ready: dict, worked_example: dict, providers: Providers
) -> None:
    reference = db.scalar(select(SalaryAccount.reference))
    db.rollback()
    txn = providers.payments.add_payin(reference, 250_000 * NAIRA)
    barrier = threading.Barrier(5)

    def deliver() -> None:
        barrier.wait()
        flw_webhook(api, txn, reference)

    threads = [threading.Thread(target=deliver) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    flw_webhook(api, txn, reference)  # and a late copy

    assert len(executions(db)) == 1
    assert balance_of(db, wallet_id=worked_example["rent"]["id"]) == 100_000 * NAIRA
    assert ledger.check_integrity(db).ok


def test_one_split_per_salary_payment_is_a_database_rule(
    api: TestClient, db: Session, ready: dict, worked_example: dict, providers: Providers
) -> None:
    pay(api, db, providers, 250_000 * NAIRA)
    first = executions(db)[0]
    db.add(
        SplitExecution(
            user_id=first.user_id,
            trigger="automatic",
            status="successful",
            salary_payment_id=first.salary_payment_id,
            base_amount_kobo=1,
            available_kobo=1,
            allocated_to_wallets_kobo=0,
            allocated_to_beneficiaries_kobo=0,
        )
    )
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()


def test_an_interrupted_split_is_finished_by_the_next_notification(
    api: TestClient, db: Session, ready: dict, worked_example: dict, providers: Providers, monkeypatch
) -> None:  # noqa: ANN001
    real = splits.rule_inputs
    calls = {"n": 0}

    def crash_once(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated crash in the middle of a split")
        return real(*args, **kwargs)

    monkeypatch.setattr(splits, "rule_inputs", crash_once)
    txn = pay(api, db, providers, 250_000 * NAIRA)  # credited, but the split crashed
    assert executions(db) == []
    assert balance_of(db) == 250_000 * NAIRA  # nothing half-moved: the run was one transaction

    reference = db.scalar(select(SalaryAccount.reference))
    db.rollback()
    assert flw_webhook(api, txn, reference).json()["outcome"] == "duplicate"  # Flutterwave retries
    assert len(executions(db)) == 1
    assert balance_of(db) == 62_500 * NAIRA


def test_held_payins_are_not_split(api: TestClient, db: Session, ready: dict, providers: Providers) -> None:
    wallet = add_wallet(api, ready, "Savings")
    active_rule(api, ready, wallet, percentage_bps=5000)
    pay(api, db, providers, 20_000_000 * NAIRA + 1)  # over the ₦20m single pay-in limit
    assert executions(db) == []
    assert balance_of(db) == 20_000_000 * NAIRA + 1
    assert preview(api, ready)["reason"] == "no_funds_available"  # Run Now can't take held money either


def test_no_active_rules_keeps_everything_in_the_salary_account(
    api: TestClient, db: Session, ready: dict, providers: Providers
) -> None:
    wallet = add_wallet(api, ready, "Savings")
    add_rule(api, ready, wallet, percentage_bps=5000)  # a draft: never runs
    paused = active_rule(api, ready, add_wallet(api, ready, "Paused"), percentage_bps=5000, priority=2)
    assert api.post(f"/v1/split-rules/{paused['id']}/pause", headers=ready).status_code == 200

    pay(api, db, providers, 100_000 * NAIRA)
    run = api.get(SPLITS, headers=ready).json()["data"][0]
    assert (run["status"], run["note"], run["remaining"]["amount_kobo"]) == (
        "successful",
        "no_active_rules",
        100_000 * NAIRA,
    )
    assert balance_of(db) == 100_000 * NAIRA


def test_priority_ties_go_to_the_earlier_rule(api: TestClient, db: Session, ready: dict, providers: Providers):
    first, second = add_wallet(api, ready, "First"), add_wallet(api, ready, "Second")
    active_rule(api, ready, first, **fixed(60_000 * NAIRA), priority=5)
    active_rule(api, ready, second, **fixed(60_000 * NAIRA), priority=5)
    pay(api, db, providers, 100_000 * NAIRA)
    assert balance_of(db, wallet_id=first["id"]) == 60_000 * NAIRA
    assert balance_of(db, wallet_id=second["id"]) == 0


def test_beneficiary_over_the_transfer_limit_is_skipped(
    api: TestClient, db: Session, ready: dict, providers: Providers
) -> None:
    mum = add_beneficiary(api, ready)
    active_rule(api, ready, mum, destination_type="beneficiary", **fixed(1_500_000 * NAIRA))
    pay(api, db, providers, 2_000_000 * NAIRA)
    run = api.get(SPLITS, headers=ready).json()["data"][0]
    detail = api.get(f"{SPLITS}/{run['id']}", headers=ready).json()
    assert detail["allocations"][0]["skip_reason"] == "transfer_limit"  # ₦1m per transfer for tier 1
    assert run["status"] == "failed"
    assert balance_of(db) == 2_000_000 * NAIRA


def test_history_survives_rule_and_destination_changes(
    api: TestClient, db: Session, ready: dict, providers: Providers
) -> None:
    wallet = add_wallet(api, ready, "Rent")
    rule = active_rule(api, ready, wallet, percentage_bps=1000)
    pay(api, db, providers, 100_000 * NAIRA)
    run_id = executions(db)[0].id

    assert api.patch(f"/v1/wallets/{wallet['id']}", json={"name": "Renamed"}, headers=ready).status_code == 200
    assert api.post(f"/v1/split-rules/{rule['id']}/pause", headers=ready).status_code == 200
    assert api.delete(f"/v1/split-rules/{rule['id']}", headers=ready).status_code == 204

    allocation = api.get(f"{SPLITS}/{run_id}", headers=ready).json()["allocations"][0]
    assert allocation["destination"]["name"] == "Rent"
    assert allocation["allocation"]["percentage"] == "10.00%"


# --- Run Now ---------------------------------------------------------------------------


def test_run_now_preview_then_confirm_with_idempotency(
    api: TestClient, db: Session, ready: dict, providers: Providers
) -> None:
    pay(api, db, providers, 100_000 * NAIRA)  # no rules yet: all of it stays unallocated
    savings = add_wallet(api, ready, "Savings")
    active_rule(api, ready, savings, percentage_bps=5000)

    shown = preview(api, ready)
    assert shown["can_run"] is True and shown["available"]["amount_kobo"] == 100_000 * NAIRA
    assert shown["allocations"][0]["requested"]["amount_kobo"] == 50_000 * NAIRA
    assert balance_of(db, wallet_id=savings["id"]) == 0  # a preview moves nothing

    done = run_now(api, ready, shown["preview_token"])
    assert done.status_code == 201, done.text
    assert done.json()["trigger"] == "run_now" and done.json()["status"] == "successful"
    assert balance_of(db, wallet_id=savings["id"]) == 50_000 * NAIRA

    again = run_now(api, ready, shown["preview_token"])  # a retry of the same request
    assert again.status_code == 200 and again.json()["id"] == done.json()["id"]
    assert balance_of(db, wallet_id=savings["id"]) == 50_000 * NAIRA

    reused = run_now(api, ready, "0" * 32)
    assert reused.status_code == 409 and reused.json()["error"]["code"] == "idempotency_key_reused"

    # Run Now only uses funds not allocated before: now ₦50,000 is left, so 50% is ₦25,000.
    assert preview(api, ready)["allocations"][0]["requested"]["amount_kobo"] == 25_000 * NAIRA
    assert ledger.check_integrity(db).ok


def test_run_now_refuses_a_stale_preview(api: TestClient, db: Session, ready: dict, providers: Providers) -> None:
    pay(api, db, providers, 100_000 * NAIRA)
    savings = add_wallet(api, ready, "Savings")
    active_rule(api, ready, savings, percentage_bps=5000)
    old = preview(api, ready)["preview_token"]
    active_rule(api, ready, add_wallet(api, ready, "Rent"), percentage_bps=2000, priority=2)  # rules changed

    stale = run_now(api, ready, old)
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "preview_outdated"
    assert balance_of(db, wallet_id=savings["id"]) == 0
    assert run_now(api, ready, stale.json()["error"]["details"]["preview_token"], key="run-now-0002").status_code == 201


def test_two_run_now_clicks_at_once_run_once(api: TestClient, db: Session, ready: dict, providers: Providers):
    pay(api, db, providers, 100_000 * NAIRA)
    savings = add_wallet(api, ready, "Savings")
    active_rule(api, ready, savings, percentage_bps=5000)
    token = preview(api, ready)["preview_token"]
    barrier, codes = threading.Barrier(2), []

    def click(key: str) -> None:
        barrier.wait()
        codes.append(run_now(api, ready, token, key=key).status_code)

    threads = [threading.Thread(target=click, args=(f"click-key-{i}",)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(codes) == [201, 409]  # the second saw the first's result: the preview is outdated
    assert balance_of(db, wallet_id=savings["id"]) == 50_000 * NAIRA


def test_run_now_never_takes_money_waiting_for_its_own_split(
    api: TestClient, db: Session, ready: dict, providers: Providers, monkeypatch
) -> None:  # noqa: ANN001
    monkeypatch.setattr(splits, "run_automatic_safely", lambda db, payment_id: None)  # the split hasn't run yet
    pay(api, db, providers, 100_000 * NAIRA)
    active_rule(api, ready, add_wallet(api, ready, "Savings"), percentage_bps=5000)
    shown = preview(api, ready)
    assert (shown["can_run"], shown["reason"]) == (False, "no_funds_available")
    refused = run_now(api, ready, shown["preview_token"])
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "no_funds_available"


def test_run_now_needs_rules_and_kyc(api: TestClient, db: Session, ready: dict, ada: dict, providers: Providers):
    pay(api, db, providers, 100_000 * NAIRA)
    shown = preview(api, ready)
    assert shown["reason"] == "no_active_rules" and shown["can_run"] is False

    approve_kyc(db, status="rejected")
    for response in (
        api.post(f"{SPLITS}/run-now/preview", headers=ada),
        run_now(api, ada, shown["preview_token"]),
    ):
        assert response.status_code == 403 and response.json()["error"]["code"] == "kyc_required"


# --- Access control ----------------------------------------------------------------------


def test_users_only_see_their_own_splits(
    api: TestClient, db: Session, outbox, ready: dict, worked_example: dict, providers: Providers
) -> None:  # noqa: ANN001
    pay(api, db, providers, 250_000 * NAIRA)
    run_id = executions(db)[0].id
    bola = user(api, outbox, "bola@example.com")
    assert api.get(f"{SPLITS}/{run_id}", headers=bola).status_code == 404
    assert api.get(SPLITS, headers=bola).json()["pagination"]["total"] == 0
    assert api.get(SPLITS).status_code == 401
    rent = worked_example["rent"]["id"]
    moved = api.post(
        f"/v1/wallets/{rent}/move-to-salary",
        json={"amount_kobo": 100},
        headers={**bola, "Idempotency-Key": "steal-attempt-1"},
    )
    assert moved.status_code in (403, 404)  # Bola isn't verified, and it isn't her wallet either


def test_admin_can_inspect_the_split_a_payin_produced(
    api: TestClient, db: Session, ready: dict, worked_example: dict, providers: Providers
) -> None:
    pay(api, db, providers, 250_000 * NAIRA)
    payment_id = db.scalar(select(SalaryPayment.id))
    db.rollback()
    admin = admin_headers(api, db)
    found = api.get("/v1/admin/splits", params={"salary_payment_id": str(payment_id)}, headers=admin).json()
    assert found["pagination"]["total"] == 1
    detail = api.get(f"/v1/admin/splits/{found['data'][0]['id']}", headers=admin).json()
    assert len(detail["allocations"]) == 4 and detail["user_id"]
    assert api.get("/v1/admin/splits", headers=ready).status_code == 403  # a customer token


# --- FR-11: Move to Salary Account ---------------------------------------------------


@pytest.fixture
def rent_with_money(api: TestClient, db: Session, ready: dict, providers: Providers) -> dict:
    rent = add_wallet(api, ready, "Rent")
    active_rule(api, ready, rent, **fixed(100_000 * NAIRA))
    pay(api, db, providers, 150_000 * NAIRA)
    assert balance_of(db, wallet_id=rent["id"]) == 100_000 * NAIRA
    return rent


def move(api: TestClient, headers: dict, wallet_id: str, amount: int, key: str = "move-key-0001"):  # noqa: ANN201
    return api.post(
        f"/v1/wallets/{wallet_id}/move-to-salary",
        json={"amount_kobo": amount},
        headers={**headers, "Idempotency-Key": key},
    )


def test_move_to_salary_preview_then_move_once(
    api: TestClient, db: Session, ready: dict, rent_with_money: dict
) -> None:
    rent = rent_with_money["id"]
    shown = api.post(f"/v1/wallets/{rent}/move-to-salary/preview", json={"amount_kobo": 30_000 * NAIRA}, headers=ready)
    assert shown.status_code == 200
    assert shown.json()["fee"]["amount_kobo"] == 0
    assert shown.json()["wallet_balance_after"]["amount_kobo"] == 70_000 * NAIRA
    assert balance_of(db, wallet_id=rent) == 100_000 * NAIRA  # preview moves nothing

    done = move(api, ready, rent, 30_000 * NAIRA)
    assert done.status_code == 201 and done.json()["replayed"] is False
    assert done.json()["salary_balance_after"]["amount_kobo"] == 80_000 * NAIRA
    again = move(api, ready, rent, 30_000 * NAIRA)
    assert again.status_code == 200 and again.json()["replayed"] is True
    assert balance_of(db, wallet_id=rent) == 70_000 * NAIRA  # moved once

    conflict = move(api, ready, rent, 10_000 * NAIRA)  # same key, different amount
    assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "reference_conflict"
    assert ledger.check_integrity(db).ok


def test_move_to_salary_rejects_more_than_the_balance(
    api: TestClient, db: Session, ready: dict, rent_with_money: dict
) -> None:
    rent = rent_with_money["id"]
    too_much = move(api, ready, rent, 100_000 * NAIRA + 1)
    assert too_much.status_code == 409 and too_much.json()["error"]["code"] == "insufficient_funds"
    preview_too_much = api.post(
        f"/v1/wallets/{rent}/move-to-salary/preview", json={"amount_kobo": 100_000 * NAIRA + 1}, headers=ready
    )
    assert preview_too_much.status_code == 409


def test_concurrent_moves_cannot_overdraw_a_wallet(
    api: TestClient, db: Session, ready: dict, rent_with_money: dict
) -> None:
    rent, barrier, codes = rent_with_money["id"], threading.Barrier(2), []

    def attempt(key: str) -> None:
        barrier.wait()
        codes.append(move(api, ready, rent, 60_000 * NAIRA, key=key).status_code)

    threads = [threading.Thread(target=attempt, args=(f"move-key-{i}",)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(codes) == [201, 409]
    assert balance_of(db, wallet_id=rent) == 40_000 * NAIRA


def test_move_to_salary_needs_kyc(api: TestClient, db: Session, ready: dict, rent_with_money: dict) -> None:
    approve_kyc(db, status="rejected")
    refused = move(api, ready, rent_with_money["id"], 100)
    assert refused.status_code == 403 and refused.json()["error"]["code"] == "kyc_required"
