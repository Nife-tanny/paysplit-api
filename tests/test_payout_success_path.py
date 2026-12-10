"""The payout SUCCESS path, through the real Flutterwave adapters (stage 13).

Why this file exists: Flutterwave's test account refuses every live transfer ("merchant is not
enabled to make transfers"), so the live demo can only show the refusal path (3 refusals, money
returned to the salary account). These tests prove the other half: when Flutterwave says a
transfer was SUCCESSFUL, PaySplit records it and marks the payout successful.

What is real and what is faked:
- REAL: the split engine, the payout worker, the ledger, the webhook route, and the Flutterwave
  adapters themselves (request building, response parsing, status mapping, webhook checks).
- FAKED: only the network. `FakeV3Api` answers like api.flutterwave.com/v3 through
  httpx.MockTransport; the v4 tests reuse `FakeV4Sandbox` from test_flutterwave_v4_payouts.

The three ways a success can reach us, each tested for v3 and v4:
1. The transfer call itself answers SUCCESSFUL.
2. A signed webhook arrives; we ask Flutterwave (never trust the body) and it says SUCCESSFUL.
3. No webhook ever arrives; the scheduler's status check (reconciliation) finds SUCCESSFUL.
"""

import json
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AuditLog, Notification
from app.providers import flutterwave_v4 as v4
from app.providers.flutterwave import FlutterwavePaymentProvider
from app.providers.flutterwave_v4 import FlutterwaveV4Payouts
from app.services import ledger
from tests import test_splits
from tests.salary_helpers import admin_headers
from tests.stage4_helpers import FLW_HASH, Providers, add_beneficiary
from tests.test_flutterwave_v4_payouts import V4_HASH, FakeV4Sandbox, sign, v4_transfer_webhook
from tests.test_payouts import (
    MUM_SHARE,
    PAYOUTS,
    SALARY,
    attempts,
    execution,
    make_due,
    run_worker,
    the_payout,
    transfer_webhook,
)
from tests.test_splits import active_rule, balance_of, pay

# Reuse the stage 6 fixtures: Ada signed in (`ada`), verified with an active salary account (`ready`).
ada = test_splits.ada
ready = test_splits.ready

TEST_KEY = SecretStr("FLWSECK_TEST-abc123-X")
V3_FEE_NAIRA = 10.75  # what Flutterwave reports as the transfer fee
V3_FEE_KOBO = 1075


@pytest.fixture(autouse=True)
def flw_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FLUTTERWAVE_SECRET_HASH", FLW_HASH)


@pytest.fixture(autouse=True)
def fresh_v4_tokens() -> None:
    v4._token_cache.clear()


@pytest.fixture
def mum(api: TestClient, ready: dict) -> dict:
    """Ada's only active rule: 25% of her salary to Mum (a beneficiary)."""
    beneficiary = add_beneficiary(api, ready)
    active_rule(api, ready, beneficiary, destination_type="beneficiary", percentage_bps=2500, priority=1)
    return beneficiary


# --- A fake api.flutterwave.com/v3 (transfers only) -------------------------------------------


class FakeV3Api:
    """Answers POST /v3/transfers and GET /v3/transfers?reference=... like Flutterwave v3.

    `create_status` is what a new transfer starts as: "NEW" (queued, the normal answer) or
    "SUCCESSFUL" (an instant answer). `set_status` is Flutterwave finishing it later.
    """

    def __init__(self) -> None:
        self.create_status = "NEW"
        self.transfers: dict[str, dict[str, Any]] = {}  # by the reference Flutterwave saw
        self.posts: list[httpx.Request] = []
        self.status_checks: list[str] = []

    def set_status(self, wire_reference: str, status: str) -> None:
        self.transfers[wire_reference]["status"] = status

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.flutterwave.com" and request.url.path == "/v3/transfers"
        assert request.headers["authorization"] == f"Bearer {TEST_KEY.get_secret_value()}"
        if request.method == "POST":
            self.posts.append(request)
            body = json.loads(request.content)
            item = {
                "id": 41_000 + len(self.transfers) + 1,
                "reference": body["reference"],
                "status": self.create_status,
                "amount": body["amount"],
                "fee": V3_FEE_NAIRA,
                "complete_message": "",
            }
            self.transfers[body["reference"]] = item
            return httpx.Response(
                200, json={"status": "success", "message": "Transfer Queued Successfully", "data": dict(item)}
            )
        wire = request.url.params["reference"]
        self.status_checks.append(wire)
        found = [dict(self.transfers[wire])] if wire in self.transfers else []
        return httpx.Response(200, json={"status": "success", "message": "Transfers fetched", "data": found})

    def only_wire_reference(self) -> str:
        (wire,) = self.transfers
        return wire


@pytest.fixture
def v3_api(providers: Providers, monkeypatch: pytest.MonkeyPatch) -> FakeV3Api:
    """Keep the fake pay-ins, but send transfers through the REAL v3 adapter to `FakeV3Api`."""
    api = FakeV3Api()
    real = FlutterwavePaymentProvider(
        TEST_KEY,
        webhook_hash=SecretStr(FLW_HASH),
        transport=httpx.MockTransport(api.handler),
        transfer_proxy_url=SecretStr("http://fixie:pass@proxy.example:80"),  # required, never dialled in tests
        test_transfer_mock="success",
    )
    fake = providers.payments
    original_webhook = fake.handle_webhook

    def handle_webhook(headers: Any, raw_body: bytes):  # noqa: ANN202
        if json.loads(raw_body).get("event") == "transfer.completed":
            return real.handle_webhook(headers, raw_body)  # the real verif-hash check and parsing
        return original_webhook(headers, raw_body)  # salary pay-ins stay on the fake

    monkeypatch.setattr(fake, "transfer", real.transfer)
    monkeypatch.setattr(fake, "verify_transfer", real.verify_transfer)
    monkeypatch.setattr(fake, "handle_webhook", handle_webhook)
    return api


@pytest.fixture
def v4_sandbox(providers: Providers, monkeypatch: pytest.MonkeyPatch) -> FakeV4Sandbox:
    """Same idea for FLUTTERWAVE_PAYOUT_API=v4: the REAL v4 adapter against the fake v4 sandbox."""
    sandbox = FakeV4Sandbox()
    client = FlutterwaveV4Payouts(
        SecretStr("v4-client-id-123"),
        SecretStr("v4-client-secret-456"),
        base_url=v4.V4_SANDBOX_BASE_URL,
        test_transfer_mock="success",
        proxy_url=SecretStr("http://fixie:pass@proxy.example:80"),
        # A lambda (not sandbox.handler itself) so a test can swap the handler after setup.
        transport=httpx.MockTransport(lambda request: sandbox.handler(request)),
    )
    real = FlutterwavePaymentProvider(TEST_KEY, v4_payouts=client, v4_webhook_hash=SecretStr(V4_HASH))
    fake = providers.payments
    original_webhook = fake.handle_webhook

    def handle_webhook(headers: Any, raw_body: bytes):  # noqa: ANN202
        if "flutterwave-signature" in headers:
            return real.handle_webhook(headers, raw_body)
        return original_webhook(headers, raw_body)

    monkeypatch.setattr(fake, "transfer", real.transfer)
    monkeypatch.setattr(fake, "verify_transfer", real.verify_transfer)
    monkeypatch.setattr(fake, "handle_webhook", handle_webhook)
    return sandbox


# --- What "recorded as successful" means, checked the same way for every path ------------------


def assert_recorded_as_successful(
    api: TestClient, db: Session, headers: dict, providers: Providers, *, transfer_id: str, fee_kobo: int
) -> None:
    """Everything a successful transfer must leave behind (FR-20, FR-24, FR-27)."""
    payout = the_payout(db)
    assert payout.status == "success"
    assert payout.provider_transfer_id == transfer_id  # Flutterwave's id, kept for support and audits
    assert payout.amount_kobo == MUM_SHARE and payout.fee_kobo == fee_kobo
    assert payout.completed_at is not None and payout.next_action_at is None  # nothing left to do
    assert payout.settlement_ledger_transaction_id is not None

    # The split run is now fully done: Successful, not Pending or Partially Completed.
    run = execution(db)
    assert (run.status, run.allocated_to_beneficiaries_kobo) == ("successful", MUM_SHARE)
    assert run.completed_at is not None

    # Money: Mum's share left the salary account once, and the books still balance.
    assert balance_of(db) == SALARY - MUM_SHARE
    report = ledger.check_integrity(db)
    db.rollback()
    assert report.ok, report
    assert report.provider_fees_kobo == providers.payments.fee_kobo + fee_kobo  # pay-in fee + transfer fee

    # Audit log + receipt notification (FR-24), exactly one of each.
    actions = list(db.scalars(select(AuditLog.action).where(AuditLog.action == "payout.succeeded")).all())
    receipts = list(db.scalars(select(Notification).where(Notification.kind == "transfer_receipt")).all())
    db.rollback()
    assert actions == ["payout.succeeded"]
    assert len(receipts) == 1 and receipts[0].data["amount_kobo"] == MUM_SHARE

    # What Ada sees through the API.
    listed = api.get(PAYOUTS, params={"status": "success"}, headers=headers).json()
    assert listed["pagination"]["total"] == 1
    assert listed["data"][0]["status"] == "success"


# --- Flutterwave v3 (FLUTTERWAVE_PAYOUT_API=v3, the default) -------------------------------------


def test_v3_signed_webhook_then_status_check_marks_the_payout_successful(
    api: TestClient, db: Session, ready: dict, mum: dict, providers: Providers, v3_api: FakeV3Api
) -> None:
    pay(api, db, providers, SALARY)

    # The split sent one transfer through the real adapter; Flutterwave queued it ("NEW").
    assert len(v3_api.posts) == 1
    sent = json.loads(v3_api.posts[0].content)
    payout = the_payout(db)
    assert sent["reference"] == payout.reference + "_PMCKDU_1"  # test-mode mock suffix added on the wire
    assert b'"amount": 50000.00' in v3_api.posts[0].content  # kobo -> exact naira, never a float
    assert (payout.status, payout.provider_transfer_id) == ("pending", "41001")
    assert execution(db).status == "pending"

    # Flutterwave finishes it and calls our webhook. The body is only a hint: we ask Flutterwave.
    wire = v3_api.only_wire_reference()
    v3_api.set_status(wire, "SUCCESSFUL")
    answer = transfer_webhook(api, wire, status="SUCCESSFUL", transfer_id=41001)
    assert answer.status_code == 200, answer.text
    assert answer.json()["outcome"] == "succeeded"
    assert v3_api.status_checks == [wire]  # exactly one status check, with the wire reference

    assert_recorded_as_successful(api, db, ready, providers, transfer_id="41001", fee_kobo=V3_FEE_KOBO)
    assert [(a.action, a.outcome, a.source) for a in attempts(db)] == [
        ("send", "succeeded", "worker"),  # the send row is updated to its final outcome
        ("status_check", "succeeded", "webhook"),
    ]

    # Flutterwave re-sends the same webhook: answered "duplicate", nothing asked, nothing paid twice.
    again = transfer_webhook(api, wire, status="SUCCESSFUL", transfer_id=41001)
    assert again.json()["outcome"] == "duplicate"
    assert len(v3_api.status_checks) == 1 and len(v3_api.posts) == 1
    assert balance_of(db) == SALARY - MUM_SHARE


def test_v3_webhook_saying_successful_is_not_believed_until_flutterwave_confirms(
    api: TestClient, db: Session, ready: dict, mum: dict, providers: Providers, v3_api: FakeV3Api
) -> None:
    pay(api, db, providers, SALARY)
    wire = v3_api.only_wire_reference()

    # A correctly signed webhook says SUCCESSFUL, but Flutterwave's API still says NEW.
    answer = transfer_webhook(api, wire, status="SUCCESSFUL", transfer_id=41001)
    assert answer.json()["outcome"] == "pending"
    assert the_payout(db).status == "pending"
    assert execution(db).status == "pending"

    # Later Flutterwave really finishes it, and the next status check (reconciliation) settles it.
    v3_api.set_status(wire, "SUCCESSFUL")
    make_due(db)
    run_worker(api, admin_headers(api, db))
    assert_recorded_as_successful(api, db, ready, providers, transfer_id="41001", fee_kobo=V3_FEE_KOBO)


def test_v3_success_found_by_reconciliation_when_no_webhook_arrives(
    api: TestClient, db: Session, ready: dict, mum: dict, providers: Providers, v3_api: FakeV3Api
) -> None:
    pay(api, db, providers, SALARY)
    v3_api.set_status(v3_api.only_wire_reference(), "SUCCESSFUL")

    # No webhook. The scheduler's worker run (every 10 minutes live) checks the status instead.
    make_due(db)
    run_worker(api, admin_headers(api, db))

    assert_recorded_as_successful(api, db, ready, providers, transfer_id="41001", fee_kobo=V3_FEE_KOBO)
    assert [(a.action, a.outcome, a.source) for a in attempts(db)] == [
        ("send", "succeeded", "worker"),
        ("status_check", "succeeded", "admin"),  # run-due was triggered by an admin here; live it's the scheduler
    ]
    assert len(v3_api.posts) == 1  # checked, never re-sent


def test_v3_instant_successful_answer_settles_on_the_send(
    api: TestClient, db: Session, ready: dict, mum: dict, providers: Providers, v3_api: FakeV3Api
) -> None:
    v3_api.create_status = "SUCCESSFUL"
    pay(api, db, providers, SALARY)

    assert_recorded_as_successful(api, db, ready, providers, transfer_id="41001", fee_kobo=V3_FEE_KOBO)
    assert [(a.action, a.outcome) for a in attempts(db)] == [("send", "succeeded")]
    assert v3_api.status_checks == []  # nothing to check: the answer was already final


# --- Flutterwave v4 (FLUTTERWAVE_PAYOUT_API=v4) --------------------------------------------------


def test_v4_signed_webhook_then_status_check_marks_the_payout_successful(
    api: TestClient, db: Session, ready: dict, mum: dict, providers: Providers, v4_sandbox: FakeV4Sandbox
) -> None:
    pay(api, db, providers, SALARY)
    assert (the_payout(db).status, the_payout(db).provider_transfer_id) == ("pending", "trf_1")

    wire = v4.to_wire_reference(the_payout(db).reference)
    v4_sandbox.set_status(wire, "SUCCESSFUL")
    body = v4_transfer_webhook(wire)
    response = api.post(
        "/webhooks/flutterwave",
        content=body,
        headers={"content-type": "application/json", "flutterwave-signature": sign(body)},
    )
    assert response.status_code == 200, response.text
    assert response.json()["outcome"] == "succeeded"

    assert_recorded_as_successful(api, db, ready, providers, transfer_id="trf_1", fee_kobo=1075)
    assert [(a.action, a.outcome, a.source) for a in attempts(db)] == [
        ("send", "succeeded", "worker"),  # the send row is updated to its final outcome
        ("status_check", "succeeded", "webhook"),
    ]


def test_v4_success_found_by_reconciliation_when_no_webhook_arrives(
    api: TestClient, db: Session, ready: dict, mum: dict, providers: Providers, v4_sandbox: FakeV4Sandbox
) -> None:
    pay(api, db, providers, SALARY)
    v4_sandbox.set_status(v4.to_wire_reference(the_payout(db).reference), "SUCCESSFUL")

    make_due(db)
    run_worker(api, admin_headers(api, db))

    assert_recorded_as_successful(api, db, ready, providers, transfer_id="trf_1", fee_kobo=1075)
    assert len(v4_sandbox.transfers) == 1  # checked, never re-sent


def test_v4_instant_successful_answer_settles_on_the_send(
    api: TestClient, db: Session, ready: dict, mum: dict, providers: Providers, v4_sandbox: FakeV4Sandbox
) -> None:
    original = v4_sandbox.handler

    def instant_success(request: httpx.Request) -> httpx.Response:
        response = original(request)
        if request.method == "POST" and request.url.path == "/direct-transfers":
            v4_sandbox.transfers[0]["status"] = "SUCCESSFUL"
            payload = response.json()
            payload["data"]["status"] = "SUCCESSFUL"
            return httpx.Response(response.status_code, json=payload)
        return response

    v4_sandbox.handler = instant_success  # type: ignore[method-assign]
    pay(api, db, providers, SALARY)

    assert_recorded_as_successful(api, db, ready, providers, transfer_id="trf_1", fee_kobo=1075)
    assert [(a.action, a.outcome) for a in attempts(db)] == [("send", "succeeded")]
