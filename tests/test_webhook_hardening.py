"""Webhook hardening: only a wrong signature is rejected; everything else signed is recorded once.

Background (Dec 9): Flutterwave re-sent old events for hours after our route first answered 404.
These tests pin down what happens to every kind of signed event we can't act on, and prove that
a storm of repeat deliveries changes the money exactly once.
"""

import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import SalaryAccount, SalaryPayment, SplitExecution, WebhookEventRecord
from app.models.ledger import LedgerTransaction
from app.providers.flutterwave import FlutterwavePaymentProvider
from app.providers.types import PayinNotFound, ProviderError
from scripts.webhook_report import report
from tests.salary_helpers import approve_with_identity, flw_webhook
from tests.stage4_helpers import FLW_HASH, Providers, user

HOOK = "/webhooks/flutterwave"
SIGNED = {"content-type": "application/json", "verif-hash": FLW_HASH}


@pytest.fixture(autouse=True)
def fake_flutterwave(providers: Providers) -> Providers:
    """Every test uses the fake provider (real signature check + parsing, no network)."""
    return providers


@pytest.fixture
def ada(api: TestClient, outbox, providers: Providers, fake_kyc) -> dict[str, str]:  # noqa: ANN001
    return user(api, outbox)


@pytest.fixture
def ready(api: TestClient, db: Session, ada: dict, fake_kyc) -> str:  # noqa: ANN001
    """Ada is verified and has an active salary account. Returns its reference."""
    approve_with_identity(db, fake_kyc)
    assert api.post("/v1/salary-account", headers=ada).json()["status"] == "active"
    return db.scalar(select(SalaryAccount.reference))


def recorded(db: Session) -> list[tuple[str, str]]:
    rows = db.execute(select(WebhookEventRecord.dedupe_key, WebhookEventRecord.outcome)).all()
    db.rollback()
    return sorted((key, outcome) for key, outcome in rows)


def count(db: Session, model: type) -> int:
    value = db.scalar(select(func.count()).select_from(model))
    db.rollback()
    return value


# --- Signed events we can't act on: 200 + recorded once ---


def test_valid_signature_unknown_reference_is_recorded_as_unmatched(
    api: TestClient, db: Session, ready: str, providers: Providers
) -> None:
    txn = providers.payments.add_payin("psva_nobody_we_know", 10_000_000)  # real at the provider, not ours
    first = flw_webhook(api, txn, "psva_nobody_we_know")
    assert (first.status_code, first.json()["outcome"]) == (200, "unmatched")
    again = flw_webhook(api, txn, "psva_nobody_we_know")
    assert (again.status_code, again.json()["outcome"]) == (200, "duplicate")
    assert recorded(db) == [(f"charge.completed:{txn}:successful", "unmatched")]
    assert count(db, SalaryPayment) == 0 and count(db, LedgerTransaction) == 0


def test_transaction_the_provider_never_heard_of_is_unmatched_not_retried(
    api: TestClient, db: Session, ready: str
) -> None:
    # Before: the verify call failed -> 503 -> Flutterwave retried forever. Now: 200, recorded.
    response = flw_webhook(api, "777777", ready)
    assert (response.status_code, response.json()["outcome"]) == (200, "unmatched_unknown_transaction")
    assert flw_webhook(api, "777777", ready).json()["outcome"] == "duplicate"
    assert recorded(db) == [("charge.completed:777777:successful", "unmatched_unknown_transaction")]
    assert count(db, SalaryPayment) == 0


def test_event_without_a_transaction_id_is_recorded(api: TestClient, db: Session, ready: str) -> None:
    body = json.dumps({"event": "charge.completed", "data": {"tx_ref": ready, "status": "successful"}})
    response = api.post(HOOK, content=body, headers=SIGNED)
    assert (response.status_code, response.json()["outcome"]) == (200, "unmatched_no_transaction_id")
    assert api.post(HOOK, content=body, headers=SIGNED).json()["outcome"] == "duplicate"
    [(key, outcome)] = recorded(db)
    assert key.startswith("charge.completed:noid:") and outcome == "unmatched_no_transaction_id"


@pytest.mark.parametrize("body", [b"not json at all", b"[1, 2, 3]", b'{"event": "charge.completed", "data": "x"}'])
def test_signed_but_unreadable_body_is_acknowledged_and_recorded(api: TestClient, db: Session, body: bytes) -> None:
    response = api.post(HOOK, content=body, headers=SIGNED)
    assert (response.status_code, response.json()["outcome"]) == (200, "ignored_malformed")
    assert api.post(HOOK, content=body, headers=SIGNED).json()["outcome"] == "duplicate"
    [(key, outcome)] = recorded(db)
    assert key.startswith("malformed:") and outcome == "ignored_malformed"


@pytest.mark.parametrize("secret", [None, "wrong-hash"])
@pytest.mark.parametrize("body", [b"not json at all", b'{"event": "charge.completed", "data": {"id": 1}}'])
def test_only_a_wrong_signature_is_rejected(api: TestClient, db: Session, secret: str | None, body: bytes) -> None:
    headers = {"content-type": "application/json"} | ({"verif-hash": secret} if secret else {})
    assert api.post(HOOK, content=body, headers=headers).status_code == 401
    assert recorded(db) == []  # forged requests leave no trace in our tables (only a log line)


def test_unknown_event_type_is_recorded_as_ignored(api: TestClient, db: Session) -> None:
    body = json.dumps({"event": "subscription.cancelled", "data": {"id": 42, "status": "cancelled"}})
    assert api.post(HOOK, content=body, headers=SIGNED).status_code == 200
    assert recorded(db) == [("subscription.cancelled:42:cancelled", "ignored_type")]


def test_unknown_transfer_reference_is_recorded_as_unmatched(api: TestClient, db: Session, providers: Providers):
    body = json.dumps(
        {"event": "transfer.completed", "data": {"id": 9001, "reference": "made_in_dashboard", "status": "SUCCESSFUL"}}
    )
    assert api.post(HOOK, content=body, headers=SIGNED).json()["outcome"] == "unmatched"
    assert api.post(HOOK, content=body, headers=SIGNED).json()["outcome"] == "duplicate"
    assert recorded(db) == [("transfer.completed:9001:successful", "unmatched")]


# --- Repeat deliveries of real events: money moves exactly once ---


def test_retry_storm_credits_and_splits_exactly_once(
    api: TestClient, db: Session, ready: str, providers: Providers
) -> None:
    txn = providers.payments.add_payin(ready, 10_000_000)
    outcomes = [flw_webhook(api, txn, ready).json()["outcome"] for _ in range(10)]
    assert outcomes == ["credited"] + ["duplicate"] * 9
    assert count(db, SalaryPayment) == 1
    assert count(db, SplitExecution) <= 1
    salary_refs = db.scalars(
        select(LedgerTransaction.reference).where(LedgerTransaction.reference.like("salary:%"))
    ).all()
    assert salary_refs == [f"salary:flutterwave:{txn}"]
    assert recorded(db) == [(f"charge.completed:{txn}:successful", "credited")]
    # The read-only report Nife runs against the real database agrees.
    assert report(db, since=None) == 0


def test_repeat_delivery_during_a_provider_outage_is_still_a_200_duplicate(
    api: TestClient, db: Session, ready: str, providers: Providers
) -> None:
    txn = providers.payments.add_payin(ready, 10_000_000)
    assert flw_webhook(api, txn, ready).json()["outcome"] == "credited"
    providers.payments.verify_fail = True  # Flutterwave's verify API is down
    response = flw_webhook(api, txn, ready)
    assert (response.status_code, response.json()["outcome"]) == (200, "duplicate")  # answered from our records
    assert count(db, SalaryPayment) == 1


def test_first_delivery_during_an_outage_still_asks_for_a_retry(
    api: TestClient, db: Session, ready: str, providers: Providers
) -> None:
    # "We can't decide YET" stays a 503: nothing is recorded, so the retry is processed normally.
    txn = providers.payments.add_payin(ready, 10_000_000)
    providers.payments.verify_fail = True
    assert flw_webhook(api, txn, ready).status_code == 503
    assert recorded(db) == []
    providers.payments.verify_fail = False
    assert flw_webhook(api, txn, ready).json()["outcome"] == "credited"


# --- The real Flutterwave adapter tells "not found" apart from "outage" ---


def adapter_answering(status: int, body: dict) -> FlutterwavePaymentProvider:
    transport = httpx.MockTransport(lambda request: httpx.Response(status, json=body))
    return FlutterwavePaymentProvider(SecretStr("FLWSECK_TEST-fake"), transport=transport)


def test_flutterwave_no_transaction_found_is_payin_not_found() -> None:
    # The exact answer Flutterwave's test API gave on Dec 9 for an unknown id.
    answer = {"status": "error", "message": "No transaction was found for this id", "data": None}
    adapter = adapter_answering(400, answer)
    with pytest.raises(PayinNotFound):
        asyncio.run(adapter.verify_payin("99999999"))
    with pytest.raises(PayinNotFound):
        asyncio.run(adapter.verify_payin("not-a-number"))


@pytest.mark.parametrize("status", [500, 502, 401])
def test_flutterwave_other_errors_stay_retryable(status: int) -> None:
    adapter = adapter_answering(status, {"status": "error", "message": "Something went wrong"})
    with pytest.raises(ProviderError) as caught:
        asyncio.run(adapter.verify_payin("123"))
    assert not isinstance(caught.value, PayinNotFound)
