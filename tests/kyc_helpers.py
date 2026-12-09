"""Shared helpers for the profile / KYC tests.

FakeVerificationProvider behaves like Didit in the ways that matter to us:
- it returns the SAME session for a user while that session is unfinished;
- it can be told what get_status should answer, or to fail like an outage.
No network calls, no real identity data.
"""

import hashlib
import hmac
import json
import threading
import time
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.providers.didit import DiditVerificationProvider, canonical_json
from app.providers.router import RegionRouter
from app.providers.types import (
    IdentifierType,
    KycDeclineReason,
    KycResult,
    KycSession,
    KycSessionState,
    ProviderError,
    VerifiedIdentity,
    WebhookEvent,
)
from app.providers.verification import VerificationProvider

DIDIT_SECRET = "didit_fake_webhook_secret_for_tests"
NG_PHONE = "08031234567"


# What Didit would call each state (so the fake's answers look like Didit's).
DIDIT_WORDS = {
    KycSessionState.OPEN: "Not Started",
    KycSessionState.NEEDS_USER_ACTION: "Resubmitted",
    KycSessionState.IN_REVIEW: "In Review",
    KycSessionState.APPROVED: "Approved",
    KycSessionState.REJECTED: "Declined",
    KycSessionState.LOOKUP_FAILED: "Declined",
    KycSessionState.CLOSED: "Abandoned",
    KycSessionState.APPROVAL_EXPIRED: "Kyc Expired",
}


class FakeVerificationProvider(VerificationProvider):
    name = "didit"  # same name as the real adapter, so webhooks from "didit" find these sessions

    def __init__(self) -> None:
        self.start_calls: list[dict] = []
        self.status_calls: list[str] = []
        self.fail = False
        self.next_result: dict[str, KycSessionState] = {}
        self.next_reason: dict[str, KycDeclineReason] = {}
        self.vendor_override: str | None = None
        self.identities: dict[str, VerifiedIdentity] = {}
        self.identity_calls: list[str] = []
        self._open: dict[str, str] = {}  # user_reference -> unfinished session id
        self._lock = threading.Lock()
        self._counter = 0

    def close_session(self, user_reference: str) -> None:
        """Simulate the user abandoning the session at the provider."""
        self._open.pop(user_reference, None)

    async def start_kyc(
        self,
        user_reference: str,
        country: str,
        *,
        id_type: IdentifierType | None = None,
        callback_url: str | None = None,
    ) -> KycSession:
        if self.fail:
            raise ProviderError("simulated outage")
        with self._lock:
            self.start_calls.append({"user": user_reference, "country": country, "id_type": id_type})
            if user_reference not in self._open:
                self._counter += 1
                self._open[user_reference] = f"sess_{self._counter}_{user_reference[:8]}"
            session_id = self._open[user_reference]
        return KycSession(
            provider=self.name,
            provider_session_id=session_id,
            hosted_url=f"https://verify.example.test/session/{session_id}",
            state=KycSessionState.OPEN,
            provider_status="Not Started",
            expires_at=datetime.now(UTC) + timedelta(days=7),
        )

    async def get_status(self, provider_session_id: str) -> KycResult:
        if self.fail:
            raise ProviderError("simulated outage")
        self.status_calls.append(provider_session_id)
        state = self.next_result.get(provider_session_id, KycSessionState.OPEN)
        user = self.vendor_override or next((u for u, s in self._open.items() if s == provider_session_id), None)
        return KycResult(
            provider=self.name,
            provider_session_id=provider_session_id,
            state=state,
            provider_status=DIDIT_WORDS[state],
            user_reference=user,
            reason=self.next_reason.get(provider_session_id),
        )

    async def get_verified_identity(self, provider_session_id: str) -> VerifiedIdentity | None:
        """Stage 5: what Didit verified. Set `identities[session_id]`; default None (like sandbox simulate)."""
        if self.fail:
            raise ProviderError("simulated outage")
        self.identity_calls.append(provider_session_id)
        return self.identities.get(provider_session_id)

    def handle_webhook(self, headers: Mapping[str, str], raw_body: bytes) -> WebhookEvent:
        raise NotImplementedError  # webhooks go through the REAL Didit adapter in tests


@pytest.fixture
def fake_kyc(client: TestClient) -> FakeVerificationProvider:
    """Installs the fake provider for NG on the test app."""
    from app.providers.registry import build_paystack, get_verification_router

    provider = FakeVerificationProvider()
    router = RegionRouter(verification={"NG": lambda: provider}, payments={"NG": build_paystack})
    client.app.dependency_overrides[get_verification_router] = lambda: router
    return provider


@pytest.fixture
def didit_webhooks(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real Didit adapter, with a fake webhook secret, answers /webhooks/didit."""
    from app.providers import registry

    monkeypatch.setitem(
        registry.WEBHOOK_PROVIDERS, "didit", lambda: DiditVerificationProvider(webhook_secret=SecretStr(DIDIT_SECRET))
    )


def complete_profile(api: TestClient, headers: dict[str, str], phone: str = NG_PHONE) -> None:
    response = api.put("/v1/me/profile", json={"country": "NG", "phone": phone}, headers=headers)
    assert response.status_code == 200, response.text


def didit_event(
    session_id: str,
    status: str,
    *,
    vendor_data: str | None,
    created_at: int,
    event_id: str | None = None,
    webhook_type: str = "status.updated",
    decision: dict | None = None,
) -> dict:
    return {
        "event_id": event_id or f"evt_{session_id}_{status}_{created_at}",
        "webhook_type": webhook_type,
        "timestamp": int(time.time()),
        "created_at": created_at,
        "environment": "sandbox",
        "session_id": session_id,
        "status": status,
        "vendor_data": vendor_data,
        # A real decision holds name/DOB: the app must never store or log it.
        "decision": decision
        or {"id_verifications": [{"first_name": "Testy", "last_name": "McTest", "status": status}]},
    }


def send_didit(api: TestClient, payload: dict, secret: str = DIDIT_SECRET, ts: int | None = None):  # noqa: ANN201
    body = json.dumps(payload).encode()
    signature = hmac.new(secret.encode(), canonical_json(payload), hashlib.sha256).hexdigest()
    headers = {"x-signature-v2": signature, "x-timestamp": str(ts if ts is not None else int(time.time()))}
    return api.post("/webhooks/didit", content=body, headers=headers)


FAKE_BVN = "22222222222"  # obviously fake; used to prove the typed number is never stored


def lookup_decision(outcome: str, *, number_found: bool = False, liveness: str | None = None) -> dict:
    """A Didit v3 decision shaped like a Nigerian BVN/NIN lookup result."""
    comparison = [
        {
            "field": "identification_number",
            "label": "BVN",
            "provided": FAKE_BVN,
            "record": FAKE_BVN if number_found else None,
            "result": "match" if number_found else "no_match",
        },
        {"field": "full_name", "provided": "Testy McTest", "record": "Other Person", "result": "no_match"},
    ]
    decision: dict = {
        "status": "Declined",
        "id_verifications": [
            {
                "status": "Declined",
                "verification_method": "id_lookup",
                "id_lookup": {
                    "source": "nga_national_id",
                    "outcome": outcome,
                    "comparison": comparison if outcome != "provider_error" else [],
                    "source_errors": [{"code": "TIMEOUT"}] if outcome == "provider_error" else [],
                },
            }
        ],
    }
    if liveness:
        decision["liveness_checks"] = [{"status": liveness, "method": "PASSIVE"}]
    return decision
