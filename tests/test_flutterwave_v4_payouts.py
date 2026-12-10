"""Flutterwave v4 payouts (Dec 9): the second route for transfers, chosen by FLUTTERWAVE_PAYOUT_API=v4.

No network. `FakeV4Sandbox` plays Flutterwave's v4 developer sandbox through httpx.MockTransport:
it hands out access tokens, keeps transfers by reference, honours X-Idempotency-Key (a repeated key
returns the first answer, like the real API) and records every header it receives.
"""

import base64
import hashlib
import hmac
import json
from typing import Any

import anyio
import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.models import Payout, PayoutAttempt
from app.providers import flutterwave_v4 as v4
from app.providers import registry
from app.providers.flutterwave import FlutterwavePaymentProvider, kobo_to_naira
from app.providers.flutterwave_v4 import FlutterwaveV4Payouts, parse_v4_webhook
from app.providers.types import (
    InvalidWebhookSignature,
    Money,
    ProviderError,
    TransferNotSent,
    TransferRequest,
    TransferStatus,
    WebhookEventType,
    WebhookNotConfigured,
)
from app.services import ledger
from tests import test_splits
from tests.salary_helpers import admin_headers
from tests.stage4_helpers import Providers, add_beneficiary
from tests.test_payouts import MUM_SHARE, SALARY, make_due, run_worker
from tests.test_splits import active_rule, pay

ada = test_splits.ada
ready = test_splits.ready

CLIENT_ID = SecretStr("v4-client-id-123")
CLIENT_SECRET = SecretStr("v4-client-secret-456")
PROXY = SecretStr("http://fixie:s3cr3t-pass@velodrome.usefixie.com:80")
V4_HASH = "v4-webhook-secret-hash"
REFERENCE = "psout_0123456789abcdef0123456789abcdef"  # the shape splits.py creates (38 characters)
REQUEST = TransferRequest(
    reference=REFERENCE,
    bank_code="044",
    account_number="0690000031",
    account_name="Forrest Green",
    amount=Money(6_250_050),  # ₦62,500.50
    narration="PaySplit transfer: Mum",
)


class FakeV4Sandbox:
    """A tiny stand-in for developersandbox-api.flutterwave.com + idp.flutterwave.com."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.token_calls = 0
        self.transfers: list[dict[str, Any]] = []  # newest first, like a list endpoint
        self.by_idempotency_key: dict[str, dict[str, Any]] = {}
        self.create_answer: tuple[int, dict] | None = None  # force an error answer for POSTs
        self.timeout_after_create = False  # record the transfer, then "lose" the answer
        self.list_fail = False

    def set_status(self, reference: str, status: str) -> None:
        for item in self.transfers:
            if item["reference"] == reference:
                item["status"] = status

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "idp.flutterwave.com":
            self.token_calls += 1
            return httpx.Response(200, json={"access_token": f"token-{self.token_calls}", "expires_in": 600})
        assert request.headers["authorization"].startswith("Bearer token-")
        if request.method == "POST" and request.url.path == "/direct-transfers":
            if self.create_answer is not None:
                return httpx.Response(self.create_answer[0], json=self.create_answer[1])
            key = request.headers["x-idempotency-key"]
            if key in self.by_idempotency_key:  # same key: the first answer, nothing new created
                return httpx.Response(201, json={"status": "success", "data": dict(self.by_idempotency_key[key])})
            body = json.loads(request.content)
            item = {
                "id": f"trf_{len(self.transfers) + 1}",
                "reference": body["reference"],
                "status": "NEW",
                "amount": body["payment_instruction"]["amount"],
                "fee": {"value": 10.75, "currency": "NGN"},
            }
            self.transfers.insert(0, item)
            self.by_idempotency_key[key] = dict(item)
            if self.timeout_after_create:
                raise httpx.ReadTimeout("lost the answer", request=request)
            return httpx.Response(201, json={"status": "success", "message": "Transfer created", "data": item})
        if request.method == "GET" and request.url.path == "/transfers":
            if self.list_fail:
                return httpx.Response(500, json={"status": "failed"})
            page = int(request.url.params.get("page", "1"))
            size = 2  # tiny pages so paging is exercised
            chunk = self.transfers[(page - 1) * size : page * size]
            return httpx.Response(200, json={"status": "success", "data": chunk})
        return httpx.Response(404, json={"status": "failed"})


@pytest.fixture(autouse=True)
def fresh_tokens() -> None:
    v4._token_cache.clear()


def payouts_client(
    sandbox: FakeV4Sandbox,
    *,
    mock: str = "success",
    proxy: SecretStr | None = PROXY,
    use_proxy: bool = True,
    base_url: str = v4.V4_SANDBOX_BASE_URL,
) -> FlutterwaveV4Payouts:
    return FlutterwaveV4Payouts(
        CLIENT_ID,
        CLIENT_SECRET,
        base_url=base_url,
        test_transfer_mock=mock,
        proxy_url=proxy,
        use_proxy=use_proxy,
        transport=httpx.MockTransport(sandbox.handler),
    )


def send(client: FlutterwaveV4Payouts, request: TransferRequest = REQUEST):  # noqa: ANN201
    return anyio.run(client.transfer, request, kobo_to_naira(request.amount.amount_minor))


def api_calls(sandbox: FakeV4Sandbox) -> list[httpx.Request]:
    return [r for r in sandbox.requests if r.url.host != "idp.flutterwave.com"]


# --- References, idempotency keys, amounts ----------------------------------------------------


def test_references_become_v4_safe_and_come_back_exactly() -> None:
    wire = v4.to_wire_reference(REFERENCE + "_r3")
    assert wire == "psout-0123456789abcdef0123456789abcdef-r3" and len(wire) == 41
    assert v4.from_wire_reference(wire) == REFERENCE + "_r3"
    with pytest.raises(TransferNotSent) as error:
        v4.to_wire_reference("x" * 43)
    assert error.value.code == "invalid_reference"


def test_idempotency_key_is_stable_and_alphanumeric() -> None:
    key = v4.idempotency_key(REFERENCE)
    assert key == v4.idempotency_key(REFERENCE) and key.isalnum() and 12 <= len(key) <= 255
    assert key != v4.idempotency_key(REFERENCE + "_r2")  # a new attempt gets a new key


def test_amount_is_written_as_an_exact_decimal() -> None:
    body = v4.body_with_amount({"a": {"value": v4._AMOUNT_PLACEHOLDER}}, "62500.50")
    assert body == b'{"a": {"value": 62500.50}}'
    with pytest.raises(ValueError):
        v4.body_with_amount({"a": 1}, "62500.50")  # no placeholder
    with pytest.raises(ValueError):
        v4.body_with_amount({"a": v4._AMOUNT_PLACEHOLDER}, "1e5")


# --- Sending ---------------------------------------------------------------------------------


def test_transfer_request_shape_scenario_and_token_reuse() -> None:
    sandbox = FakeV4Sandbox()
    client = payouts_client(sandbox)
    result = send(client)
    assert (result.status, result.provider_status, result.provider_transfer_id) == (
        TransferStatus.PENDING,
        "NEW",
        "trf_1",
    )
    assert result.reference == REFERENCE  # ours, not the hyphenated wire form
    assert result.fee_kobo == 1075

    post = api_calls(sandbox)[0]
    assert post.url.path == "/direct-transfers"
    assert post.headers["x-scenario-key"] == "scenario:successful"
    assert post.headers["x-idempotency-key"] == v4.idempotency_key(REFERENCE)
    assert len(post.headers["x-trace-id"]) >= 12
    assert b'"value": 62500.50' in post.content  # naira, exact, no float
    body = json.loads(post.content)
    assert body["reference"] == "psout-0123456789abcdef0123456789abcdef"
    assert body["payment_instruction"]["recipient"]["bank"] == {"account_number": "0690000031", "code": "044"}

    send(client, TransferRequest(**{**REQUEST.__dict__, "reference": REFERENCE + "_r2"}))
    assert sandbox.token_calls == 1  # the 10-minute token is reused, not fetched per call


@pytest.mark.parametrize(
    ("mock", "base_url", "header"),
    [
        ("failure", v4.V4_SANDBOX_BASE_URL, "scenario:insufficient_balance"),
        ("none", v4.V4_SANDBOX_BASE_URL, None),  # stays pending in the sandbox
        ("success", "https://f4bexperience.flutterwave.com", None),  # never outside the sandbox
    ],
)
def test_scenario_header_only_in_the_sandbox(mock: str, base_url: str, header: str | None) -> None:
    sandbox = FakeV4Sandbox()
    send(payouts_client(sandbox, mock=mock, base_url=base_url))
    assert api_calls(sandbox)[0].headers.get("x-scenario-key") == header


def test_resend_with_the_same_reference_never_creates_a_second_transfer() -> None:
    sandbox = FakeV4Sandbox()
    client = payouts_client(sandbox)
    first, second = send(client), send(client)
    assert first.provider_transfer_id == second.provider_transfer_id == "trf_1"
    assert len(sandbox.transfers) == 1


@pytest.mark.parametrize(
    ("status", "body", "expected", "code"),
    [
        (
            400,
            {"status": "failed", "error": {"type": "INSUFFICIENT_BALANCE", "message": "Low balance"}},
            TransferNotSent,
            "rejected_by_provider",
        ),
        (
            409,
            {"status": "failed", "error": {"type": "RESOURCE_CONFLICT", "message": "Resource conflict"}},
            ProviderError,
            None,
        ),
        (400, {"status": "failed", "error": {"message": "Duplicate reference"}}, ProviderError, None),
        (403, {"status": "failed", "message": "Please enable IP Whitelisting"}, TransferNotSent, "ip_not_whitelisted"),
        (401, {"status": "failed", "error": {"type": "UNAUTHORIZED"}}, TransferNotSent, "provider_auth_failed"),
        (500, {"status": "failed"}, ProviderError, None),
        (429, {"status": "failed"}, ProviderError, None),
    ],
)
def test_refusals_are_classified(status: int, body: dict, expected: type, code: str | None) -> None:
    sandbox = FakeV4Sandbox()
    sandbox.create_answer = (status, body)
    with pytest.raises(expected) as error:
        send(payouts_client(sandbox))
    if expected is TransferNotSent:
        assert error.value.code == code
    else:
        assert not isinstance(error.value, TransferNotSent)  # "unknown": check before any retry


def test_a_lost_answer_is_uncertain_not_failed() -> None:
    sandbox = FakeV4Sandbox()
    sandbox.timeout_after_create = True
    with pytest.raises(ProviderError) as error:
        send(payouts_client(sandbox))
    assert not isinstance(error.value, TransferNotSent)
    assert len(sandbox.transfers) == 1  # it does exist at Flutterwave


# --- The proxy rule and configuration ---------------------------------------------------------


def test_no_fixie_url_refuses_without_any_network_call() -> None:
    sandbox = FakeV4Sandbox()
    client = payouts_client(sandbox, proxy=None)
    with pytest.raises(TransferNotSent) as error:
        send(client)
    assert error.value.code == "proxy_not_configured"
    with pytest.raises(TransferNotSent):
        anyio.run(client.verify_transfer, REFERENCE)
    assert sandbox.requests == []  # not even the login call
    assert client.setup()["transfer_route"] == "refused_no_proxy"


def test_proxy_is_used_unless_switched_off() -> None:
    with_proxy = FlutterwaveV4Payouts(CLIENT_ID, CLIENT_SECRET, proxy_url=PROXY)
    assert with_proxy.client_options()["proxy"] == PROXY.get_secret_value()
    assert with_proxy.client_options()["trust_env"] is False
    direct = FlutterwaveV4Payouts(CLIENT_ID, CLIENT_SECRET, proxy_url=None, use_proxy=False)
    assert "proxy" not in direct.client_options()
    assert direct.setup()["transfer_route"] == "direct"


def test_missing_credentials_or_failed_login_mean_not_sent() -> None:
    sandbox = FakeV4Sandbox()
    client = FlutterwaveV4Payouts(None, None, proxy_url=PROXY, transport=httpx.MockTransport(sandbox.handler))
    with pytest.raises(TransferNotSent) as error:
        send(client)
    assert error.value.code == "provider_not_configured"

    def refuse_login(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "invalid_client"})

    client = FlutterwaveV4Payouts(
        CLIENT_ID, CLIENT_SECRET, proxy_url=PROXY, transport=httpx.MockTransport(refuse_login)
    )
    with pytest.raises(TransferNotSent) as error:
        send(client)
    assert error.value.code == "provider_auth_failed"


def test_setup_check_shows_no_secrets() -> None:
    setup = payouts_client(FakeV4Sandbox()).setup()
    text = json.dumps(setup)
    for secret in (CLIENT_ID, CLIENT_SECRET, PROXY):
        assert secret.get_secret_value() not in text
    assert setup["payout_api"] == "v4" and setup["v4_sandbox"] is True


# --- Status checks ---------------------------------------------------------------------------


def test_verify_finds_our_reference_across_pages_and_maps_statuses() -> None:
    sandbox = FakeV4Sandbox()
    client = payouts_client(sandbox)
    send(client)
    for n in range(2, 6):  # four newer transfers push ours to page 3 (pages of 2)
        send(client, TransferRequest(**{**REQUEST.__dict__, "reference": f"psout_{n:032x}"}))
    sandbox.set_status("psout-0123456789abcdef0123456789abcdef", "SUCCESSFUL")
    result = anyio.run(client.verify_transfer, REFERENCE)
    assert result is not None and result.status is TransferStatus.SUCCESS and result.reference == REFERENCE

    sandbox.set_status("psout-0123456789abcdef0123456789abcdef", "FAILED")
    failed = anyio.run(client.verify_transfer, REFERENCE)
    assert failed is not None and failed.status is TransferStatus.FAILED and failed.failure_reason


def test_verify_says_not_found_only_after_reading_the_whole_list() -> None:
    sandbox = FakeV4Sandbox()
    client = payouts_client(sandbox)
    send(client, TransferRequest(**{**REQUEST.__dict__, "reference": "psout_" + "f" * 32}))
    assert anyio.run(client.verify_transfer, REFERENCE) is None  # one short page: end of the list

    for n in range(20):  # more full pages than we are willing to read
        send(client, TransferRequest(**{**REQUEST.__dict__, "reference": f"psout_{n:032x}"}))
    with pytest.raises(ProviderError):
        anyio.run(client.verify_transfer, REFERENCE)  # "unknown", never "not found"

    sandbox.list_fail = True
    with pytest.raises(ProviderError):
        anyio.run(client.verify_transfer, REFERENCE)


# --- Webhooks --------------------------------------------------------------------------------


def sign(body: bytes, secret: str = V4_HASH) -> str:
    return base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()


def v4_transfer_webhook(reference: str, status: str = "SUCCESSFUL") -> bytes:
    payload = {
        "webhook_id": "wbk_1",
        "timestamp": 1765300000,
        "type": "transfer.disburse",
        "data": {"id": "trf_1", "reference": reference, "status": status, "bank": {"account_number": "0690000031"}},
    }
    return json.dumps(payload).encode()


def test_v4_webhook_signature_is_checked_and_reference_mapped_back() -> None:
    body = v4_transfer_webhook("psout-0123456789abcdef0123456789abcdef-r2")
    event = parse_v4_webhook(SecretStr(V4_HASH), sign(body), body)
    assert event.type is WebhookEventType.TRANSFER_UPDATED
    assert event.data["reference"] == REFERENCE + "_r2"
    assert "0690000031" not in json.dumps(event.data)  # no account numbers kept

    with pytest.raises(InvalidWebhookSignature):
        parse_v4_webhook(SecretStr(V4_HASH), sign(body, "wrong"), body)
    with pytest.raises(InvalidWebhookSignature):
        parse_v4_webhook(SecretStr(V4_HASH), sign(body), body + b" ")  # body changed after signing
    with pytest.raises(WebhookNotConfigured):
        parse_v4_webhook(None, sign(body), body)


def test_provider_routes_payouts_and_webhooks_by_api_version() -> None:
    sandbox = FakeV4Sandbox()
    provider = FlutterwavePaymentProvider(
        SecretStr("FLWSECK_TEST-abc-X"),
        webhook_hash=SecretStr("v3-hash"),
        v4_payouts=payouts_client(sandbox),
        v4_webhook_hash=SecretStr(V4_HASH),
    )
    assert anyio.run(provider.transfer, REQUEST).provider_transfer_id == "trf_1"
    assert provider.transfer_setup()["payout_api"] == "v4"
    body = v4_transfer_webhook("psout-0123456789abcdef0123456789abcdef")
    assert provider.handle_webhook({"flutterwave-signature": sign(body)}, body).data["reference"] == REFERENCE
    v3_body = json.dumps({"event": "charge.completed", "data": {"id": 1, "tx_ref": "x", "status": "successful"}})
    v3_event = provider.handle_webhook({"verif-hash": "v3-hash"}, v3_body.encode())  # pay-ins stay on v3
    assert v3_event.type is WebhookEventType.PAYIN_CONFIRMED


def test_registry_builds_v4_payouts_only_when_chosen(monkeypatch: pytest.MonkeyPatch) -> None:
    base = {"flutterwave_secret_key": "FLWSECK_TEST-abc-X", "fixie_url": PROXY.get_secret_value()}
    monkeypatch.setattr(registry, "get_settings", lambda: Settings(**base))
    assert registry.build_flutterwave().transfer_setup()["payout_api"] == "v3"
    chosen = {
        **base,
        "flutterwave_payout_api": "v4",
        "flutterwave_v4_client_id": "id-1",
        "flutterwave_v4_client_secret": "secret-1",
    }
    monkeypatch.setattr(registry, "get_settings", lambda: Settings(**chosen))
    setup = registry.build_flutterwave().transfer_setup()
    assert (setup["payout_api"], setup["transfer_route"], setup["v4_credentials_configured"]) == (
        "v4",
        "fixie_proxy",
        True,
    )


# --- End to end through the payout worker -----------------------------------------------------


@pytest.fixture
def v4_sandbox(providers: Providers, monkeypatch: pytest.MonkeyPatch) -> FakeV4Sandbox:
    """Keep the fake pay-ins, but send transfers through the REAL v4 adapter to the fake sandbox."""
    sandbox = FakeV4Sandbox()
    provider = FlutterwavePaymentProvider(
        SecretStr("FLWSECK_TEST-abc-X"), v4_payouts=payouts_client(sandbox), v4_webhook_hash=SecretStr(V4_HASH)
    )
    fake = providers.payments
    original_webhook = fake.handle_webhook

    def handle_webhook(headers: Any, raw_body: bytes):  # noqa: ANN202
        if "flutterwave-signature" in headers:
            return provider.handle_webhook(headers, raw_body)
        return original_webhook(headers, raw_body)

    monkeypatch.setattr(fake, "transfer", provider.transfer)
    monkeypatch.setattr(fake, "verify_transfer", provider.verify_transfer)
    monkeypatch.setattr(fake, "handle_webhook", handle_webhook)
    return sandbox


@pytest.fixture
def mum(api: TestClient, ready: dict) -> dict:
    beneficiary = add_beneficiary(api, ready)
    active_rule(api, ready, beneficiary, destination_type="beneficiary", percentage_bps=2500, priority=1)
    return beneficiary


def test_split_pays_mum_through_v4_and_a_signed_webhook_settles_it(
    api: TestClient, db: Session, ready: dict, mum: dict, providers: Providers, v4_sandbox: FakeV4Sandbox
) -> None:
    pay(api, db, providers, SALARY)
    payout = db.scalars(select(Payout)).one()
    db.rollback()
    assert (payout.status, payout.provider_transfer_id) == ("pending", "trf_1")
    post = api_calls(v4_sandbox)[0]
    assert b'"value": 50000.00' in post.content and post.headers["x-scenario-key"] == "scenario:successful"

    wire = v4.to_wire_reference(payout.reference)
    v4_sandbox.set_status(wire, "SUCCESSFUL")
    body = v4_transfer_webhook(wire)
    headers = {"content-type": "application/json", "flutterwave-signature": sign(body)}
    first = api.post("/webhooks/flutterwave", content=body, headers=headers)
    assert first.status_code == 200, first.text
    again = api.post("/webhooks/flutterwave", content=body, headers=headers)
    assert again.status_code == 200 and again.json()["outcome"] == "duplicate"
    forged = api.post("/webhooks/flutterwave", content=body, headers={**headers, "flutterwave-signature": "bad"})
    assert forged.status_code == 401

    payout = db.scalars(select(Payout)).one()
    db.rollback()
    assert payout.status == "success" and payout.amount_kobo == MUM_SHARE
    report = ledger.check_integrity(db)
    db.rollback()
    assert report.ok, report
    assert report.provider_fees_kobo == providers.payments.fee_kobo + 1075  # v4's {"value": 10.75} fee


def test_a_lost_answer_is_checked_with_v4_and_never_paid_twice(
    api: TestClient, db: Session, ready: dict, mum: dict, providers: Providers, v4_sandbox: FakeV4Sandbox
) -> None:
    v4_sandbox.timeout_after_create = True
    pay(api, db, providers, SALARY)
    v4_sandbox.timeout_after_create = False
    outcomes = [a.outcome for a in db.scalars(select(PayoutAttempt)).all()]
    db.rollback()
    assert outcomes == ["uncertain"]

    make_due(db, minutes_ago=6)
    run_worker(api, admin_headers(api, db))
    assert len(v4_sandbox.transfers) == 1  # found by the status check: no second transfer
    payout = db.scalars(select(Payout)).one()
    db.rollback()
    assert payout.status == "pending" and payout.provider_transfer_id == "trf_1"
