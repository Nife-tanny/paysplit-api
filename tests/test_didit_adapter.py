"""The Didit adapter's API calls (start_kyc, get_status), with a fake HTTP transport.

No network: httpx.MockTransport answers like Didit's documented API, and each
test checks what we SEND (no personal data, our user id as vendor_data) and how
we read the answer.
"""

import asyncio
import json

import httpx
import pytest
from pydantic import SecretStr

from app.providers.didit import DiditVerificationProvider, classify_decline, map_state
from app.providers.types import IdentifierType, KycCheckStatus, KycDeclineReason, KycSessionState, ProviderError
from tests.kyc_helpers import FAKE_BVN, lookup_decision

WORKFLOW = "11111111-2222-3333-4444-555555555555"


def adapter(handler) -> DiditVerificationProvider:  # noqa: ANN001
    return DiditVerificationProvider(
        api_key=SecretStr("fake_api_key"), workflow_id=WORKFLOW, transport=httpx.MockTransport(handler)
    )


def session_body(status: str = "Not Started") -> dict:
    return {
        "session_id": "sess-123",
        "session_number": 1,
        "session_token": "tok",
        "url": "https://verify.didit.me/session/tok",
        "vendor_data": "user-uuid",
        "status": status,
        "expires_at": "2026-12-16T09:38:23.999047Z",
        "workflow_id": WORKFLOW,
    }


def test_start_kyc_sends_only_our_reference_and_reads_the_hosted_url() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"], seen["path"] = request.method, request.url.path
        seen["api_key"] = request.headers.get("x-api-key")
        seen["body"] = json.loads(request.content)
        return httpx.Response(201, json=session_body())

    session = asyncio.run(
        adapter(handler).start_kyc(
            "user-uuid", "ng", id_type=IdentifierType.NIN, callback_url="https://api.example/v1/kyc/return"
        )
    )
    assert (seen["method"], seen["path"], seen["api_key"]) == ("POST", "/v3/session/", "fake_api_key")
    assert seen["body"] == {
        "workflow_id": WORKFLOW,
        "vendor_data": "user-uuid",
        "metadata": {"country": "NG"},
        "expected_details": {"identification_number_type": "NIN"},
        "callback": "https://api.example/v1/kyc/return",
    }
    assert session.provider_session_id == "sess-123"
    assert session.hosted_url == "https://verify.didit.me/session/tok"
    assert session.state is KycSessionState.OPEN
    assert session.status is KycCheckStatus.PENDING
    assert session.expires_at is not None and session.expires_at.year == 2026


def test_start_kyc_without_id_type_or_callback_sends_neither() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(201, json=session_body())

    asyncio.run(adapter(handler).start_kyc("user-uuid", "NG"))
    assert "expected_details" not in seen["body"] and "callback" not in seen["body"]


@pytest.mark.parametrize(
    ("status_code", "body"),
    [
        (400, {"detail": "insufficient credits"}),
        (401, {"detail": "Invalid API key"}),
        (201, {"session_id": "x"}),  # no url
        (201, {**session_body(), "status": "Something New"}),  # status we don't understand
        (500, None),
    ],
)
def test_start_kyc_failures_raise_provider_error(status_code: int, body: dict | None) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json=body) if body is not None else httpx.Response(status_code)

    with pytest.raises(ProviderError) as info:
        asyncio.run(adapter(handler).start_kyc("user-uuid", "NG"))
    assert "insufficient" not in str(info.value)  # only the status code, never the provider's body


def test_network_errors_and_missing_config_raise_provider_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timed out")

    with pytest.raises(ProviderError):
        asyncio.run(adapter(handler).start_kyc("user-uuid", "NG"))
    with pytest.raises(ProviderError):
        asyncio.run(DiditVerificationProvider().start_kyc("user-uuid", "NG"))
    with pytest.raises(ProviderError):
        asyncio.run(DiditVerificationProvider().get_status("sess-123"))


@pytest.mark.parametrize(
    ("didit_status", "state"),
    [
        ("Approved", KycSessionState.APPROVED),
        ("Declined", KycSessionState.REJECTED),
        ("In Review", KycSessionState.IN_REVIEW),
        ("Kyc Expired", KycSessionState.APPROVAL_EXPIRED),
        ("Abandoned", KycSessionState.CLOSED),
    ],
)
def test_get_status_reads_the_decision(didit_status: str, state: KycSessionState) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v3/session/sess-123/decision/"
        return httpx.Response(
            200,
            json={
                "session_id": "sess-123",
                "status": didit_status,
                "vendor_data": "user-uuid",
                "id_verifications": [{"first_name": "Testy", "date_of_birth": "1990-01-01"}],
            },
        )

    result = asyncio.run(adapter(handler).get_status("sess-123"))
    assert result.state is state
    assert result.provider_status == didit_status
    assert result.user_reference == "user-uuid"
    assert "Testy" not in repr(result)  # personal data from the decision is not carried along


def test_get_status_unknown_session_raises() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "Not found."})

    with pytest.raises(ProviderError):
        asyncio.run(adapter(handler).get_status("missing"))


def test_every_documented_didit_status_has_a_state() -> None:
    documented = [
        "Not Started",
        "In Progress",
        "Awaiting User",
        "Resubmitted",
        "In Review",
        "Approved",
        "Declined",
        "Abandoned",
        "Expired",
        "Kyc Expired",
    ]
    assert all(map_state(s) is not None for s in documented)
    assert map_state("approved") is None  # case-sensitive: never guess
    assert map_state("KYC Expired") is None


# --- Why was it declined? (Simple workflows lock every lookup failure to "Declined") ---


@pytest.mark.parametrize(
    ("decision", "state", "reason"),
    [
        (lookup_decision("no_match"), KycSessionState.LOOKUP_FAILED, KycDeclineReason.ID_NOT_FOUND),
        (
            lookup_decision("no_match", number_found=True),
            KycSessionState.LOOKUP_FAILED,
            KycDeclineReason.DETAILS_MISMATCH,
        ),
        (lookup_decision("partial_match"), KycSessionState.LOOKUP_FAILED, KycDeclineReason.DETAILS_MISMATCH),
        (lookup_decision("provider_error"), KycSessionState.LOOKUP_FAILED, KycDeclineReason.PROVIDER_UNAVAILABLE),
        (lookup_decision("format_rejected"), KycSessionState.LOOKUP_FAILED, KycDeclineReason.ID_NOT_FOUND),
        # The lookup matched but the selfie failed: that's about the person, so Rejected.
        (lookup_decision("match", liveness="Declined"), KycSessionState.REJECTED, KycDeclineReason.LIVENESS_FAILED),
        (
            {"face_matches": [{"status": "Declined", "score": 12.0}]},
            KycSessionState.REJECTED,
            KycDeclineReason.FACE_MISMATCH,
        ),
        ({"liveness": {"status": "Declined"}}, KycSessionState.REJECTED, KycDeclineReason.LIVENESS_FAILED),  # v2 shape
        ({"id_verifications": [{"status": "Declined"}]}, KycSessionState.REJECTED, KycDeclineReason.OTHER),
        ({}, KycSessionState.REJECTED, KycDeclineReason.OTHER),  # e.g. a sandbox simulation without details
        (None, KycSessionState.REJECTED, KycDeclineReason.OTHER),
    ],
)
def test_declines_are_classified(decision, state: KycSessionState, reason: KycDeclineReason) -> None:  # noqa: ANN001
    assert classify_decline(decision) == (state, reason)


def test_get_status_classifies_a_declined_lookup_without_keeping_the_number() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={**lookup_decision("no_match"), "vendor_data": "user-uuid"})

    result = asyncio.run(adapter(handler).get_status("sess-123"))
    assert (result.state, result.reason) == (KycSessionState.LOOKUP_FAILED, KycDeclineReason.ID_NOT_FOUND)
    assert result.status is KycCheckStatus.REJECTED  # the Scope's 4-value status is still "rejected"
    assert FAKE_BVN not in repr(result)


# --- Stage 5: reading the verified BVN/NIN from a decision (never stored) ---

from app.providers.didit import extract_identity  # noqa: E402


def _lookup(status: str = "Approved", service: str = "nga_nin", number: str = "12345678901") -> dict:
    return {
        "status": status,
        "validations": [{"service_id": service, "source_data": {"identification_number": number}}],
    }


def test_identity_is_read_from_an_approved_lookup() -> None:
    identity = extract_identity({"database_validations": [_lookup()]})
    assert identity is not None and (identity.id_type, identity.number) == (IdentifierType.NIN, "12345678901")
    bvn = extract_identity({"database_validations": [_lookup(service="nga_bvn")]})
    assert bvn is not None and bvn.id_type is IdentifierType.BVN


def test_identity_type_falls_back_to_expected_details() -> None:
    decision = {
        "expected_details": {"identification_number_type": "BVN"},
        "database_validations": [_lookup(service="nga_lookup")],
    }
    identity = extract_identity(decision)
    assert identity is not None and identity.id_type is IdentifierType.BVN


def test_no_identity_when_lookup_missing_declined_or_type_unknown() -> None:
    assert extract_identity({"database_validations": None}) is None  # what sandbox simulate returns
    assert extract_identity({}) is None
    assert extract_identity({"database_validations": [_lookup(status="Declined")]}) is None
    assert extract_identity({"database_validations": [_lookup(service="unknown")]}) is None
