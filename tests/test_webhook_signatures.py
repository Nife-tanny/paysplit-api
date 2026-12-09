"""Webhook signature tests: real events are accepted, forged or replayed ones are rejected.

All secrets and payloads here are fake test values.
"""

import hashlib
import hmac
import json
import time

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.providers.didit import DiditVerificationProvider, canonical_json, map_status
from app.providers.paystack import PaystackPaymentProvider
from app.providers.types import InvalidWebhookSignature, KycCheckStatus, WebhookEventType, WebhookNotConfigured

PAYSTACK_KEY = "sk_test_fake_key_for_tests"
DIDIT_SECRET = "didit_fake_webhook_secret"


def paystack_body(event: str = "charge.success") -> bytes:
    return json.dumps(
        {
            "event": event,
            "data": {
                "id": 123,
                "reference": "ref_1",
                "amount": 50000,
                "currency": "NGN",
                "status": "success",
                "channel": "card",
                "customer": {"email": "someone@example.com"},
                "paid_at": "2026-12-09T01:00:00.000Z",
            },
        }
    ).encode()


def paystack_sign(body: bytes, key: str = PAYSTACK_KEY) -> str:
    return hmac.new(key.encode(), body, hashlib.sha512).hexdigest()


def didit_payload(status: str = "Approved") -> dict:
    return {
        "event_id": "evt_1",
        "session_id": "sess_1",
        "status": status,
        "webhook_type": "status.updated",
        "vendor_data": "user_42",
        "created_at": 1765242000,
        "timestamp": 1765242000,
        "environment": "sandbox",
        "decision": {"score": 99.0},
    }


def didit_headers(payload: dict, secret: str = DIDIT_SECRET, ts: int | None = None) -> dict[str, str]:
    signature = hmac.new(secret.encode(), canonical_json(payload), hashlib.sha256).hexdigest()
    return {"x-signature-v2": signature, "x-timestamp": str(ts if ts is not None else int(time.time()))}


# --- Paystack ---


def test_paystack_valid_signature_is_accepted_and_normalized() -> None:
    body = paystack_body()
    event = PaystackPaymentProvider(SecretStr(PAYSTACK_KEY)).handle_webhook(
        {"x-paystack-signature": paystack_sign(body)}, body
    )
    assert event.type is WebhookEventType.PAYIN_CONFIRMED
    assert event.dedupe_key == "charge.success:123"
    assert event.data["amount_minor"] == 50000
    assert "customer" not in event.data  # PII is dropped


def test_paystack_transfer_events_are_recognised() -> None:
    body = paystack_body("transfer.failed")
    event = PaystackPaymentProvider(SecretStr(PAYSTACK_KEY)).handle_webhook(
        {"x-paystack-signature": paystack_sign(body)}, body
    )
    assert event.type is WebhookEventType.TRANSFER_UPDATED


@pytest.mark.parametrize(
    "headers",
    [
        {},  # missing signature
        {"x-paystack-signature": "0" * 128},  # wrong signature
        {"x-paystack-signature": paystack_sign(paystack_body(), key="sk_test_attacker")},  # signed with wrong key
    ],
)
def test_paystack_forged_webhooks_are_rejected(headers: dict[str, str]) -> None:
    with pytest.raises(InvalidWebhookSignature):
        PaystackPaymentProvider(SecretStr(PAYSTACK_KEY)).handle_webhook(headers, paystack_body())


def test_paystack_tampered_body_is_rejected() -> None:
    body = paystack_body()
    signature = paystack_sign(body)
    tampered = body.replace(b"50000", b"99999")
    with pytest.raises(InvalidWebhookSignature):
        PaystackPaymentProvider(SecretStr(PAYSTACK_KEY)).handle_webhook({"x-paystack-signature": signature}, tampered)


def test_paystack_without_key_fails_closed() -> None:
    body = paystack_body()
    with pytest.raises(WebhookNotConfigured):
        PaystackPaymentProvider(None).handle_webhook({"x-paystack-signature": paystack_sign(body)}, body)


# --- Didit ---


def test_didit_valid_v2_signature_is_accepted() -> None:
    payload = didit_payload()
    raw = json.dumps(payload, indent=2).encode()  # spacing differs from canonical form: V2 still matches
    event = DiditVerificationProvider(SecretStr(DIDIT_SECRET)).handle_webhook(didit_headers(payload), raw)
    assert event.type is WebhookEventType.KYC_UPDATED
    assert event.dedupe_key == "evt_1"
    assert event.data["status"] == "approved"
    assert "decision" not in event.data


def test_didit_raw_signature_fallback_is_accepted() -> None:
    raw = json.dumps(didit_payload()).encode()
    headers = {
        "x-signature": hmac.new(DIDIT_SECRET.encode(), raw, hashlib.sha256).hexdigest(),
        "x-timestamp": str(int(time.time())),
    }
    assert DiditVerificationProvider(SecretStr(DIDIT_SECRET)).handle_webhook(headers, raw).dedupe_key == "evt_1"


def test_didit_wrong_secret_is_rejected() -> None:
    payload = didit_payload()
    with pytest.raises(InvalidWebhookSignature):
        DiditVerificationProvider(SecretStr(DIDIT_SECRET)).handle_webhook(
            didit_headers(payload, secret="attacker"), json.dumps(payload).encode()
        )


def test_didit_replayed_old_webhook_is_rejected() -> None:
    payload = didit_payload()
    old = int(time.time()) - 3600
    with pytest.raises(InvalidWebhookSignature):
        DiditVerificationProvider(SecretStr(DIDIT_SECRET)).handle_webhook(
            didit_headers(payload, ts=old), json.dumps(payload).encode()
        )


def test_didit_tampered_status_is_rejected() -> None:
    payload = didit_payload("Declined")
    headers = didit_headers(payload)
    payload["status"] = "Approved"
    with pytest.raises(InvalidWebhookSignature):
        DiditVerificationProvider(SecretStr(DIDIT_SECRET)).handle_webhook(headers, json.dumps(payload).encode())


@pytest.mark.parametrize(
    ("didit_status", "expected"),
    [
        ("Approved", KycCheckStatus.APPROVED),
        ("Declined", KycCheckStatus.REJECTED),
        ("In Review", KycCheckStatus.IN_REVIEW),
        ("In Progress", KycCheckStatus.PENDING),
        ("Abandoned", KycCheckStatus.PENDING),
        ("Kyc Expired", KycCheckStatus.PENDING),
        ("approved", KycCheckStatus.PENDING),  # Didit statuses are case-sensitive; never guess "approved"
    ],
)
def test_didit_status_mapping(didit_status: str, expected: KycCheckStatus) -> None:
    assert map_status(didit_status) is expected


# --- HTTP endpoint ---


@pytest.fixture
def paystack_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pretend a Paystack key is configured (a fake one) for endpoint tests."""
    from app.providers import registry

    monkeypatch.setitem(
        registry.WEBHOOK_PROVIDERS, "paystack", lambda: PaystackPaymentProvider(SecretStr(PAYSTACK_KEY))
    )


@pytest.mark.usefixtures("paystack_configured")
def test_webhook_endpoint_rejects_forged_request(client: TestClient) -> None:
    response = client.post("/webhooks/paystack", content=paystack_body(), headers={"x-paystack-signature": "forged"})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"


@pytest.mark.usefixtures("paystack_configured")
def test_webhook_endpoint_accepts_signed_request(client: TestClient) -> None:
    body = paystack_body()
    response = client.post("/webhooks/paystack", content=body, headers={"x-paystack-signature": paystack_sign(body)})
    assert response.status_code == 200
    assert response.json()["received"] is True
    # Paystack is not the salary account provider (Flutterwave is), so its pay-ins never credit anyone.
    assert response.json()["outcome"] == "ignored_not_payin_provider"


def test_webhook_endpoint_unknown_provider_is_404(client: TestClient) -> None:
    assert client.post("/webhooks/unknown", content=b"{}").status_code == 404


def test_paystack_has_no_webhook_route(client: TestClient) -> None:
    # Paystack is only the account-name lookup fallback: nothing it could send is acted on.
    body = paystack_body()
    assert client.post("/webhooks/paystack", content=body, headers={"x-paystack-signature": "x"}).status_code == 404


def test_webhook_endpoint_without_secret_asks_provider_to_retry(client: TestClient) -> None:
    # No DIDIT_WEBHOOK_SECRET in tests: 503 makes Didit retry instead of dropping the event.
    response = client.post("/webhooks/didit", content=b"{}")
    assert response.status_code == 503
