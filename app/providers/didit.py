"""Didit adapter for the VerificationProvider port (Nigeria: BVN/NIN lookup + liveness).

Flow:
1. start_kyc: POST https://verification.didit.me/v3/session/ with our workflow id
   and our internal user id as `vendor_data`. Didit returns a hosted `url`.
   For the same workflow + vendor_data, Didit returns the user's UNFINISHED session
   instead of creating a new one, so "start" doubles as "resume".
2. The user opens that URL and completes BVN/NIN + liveness on Didit's page,
   so PaySplit never handles the raw BVN/NIN or face images.
3. Didit sends a signed webhook with the decision; handle_webhook verifies it.
   If a webhook is missed (Didit retries only twice), get_status asks
   GET /v3/session/{id}/decision/ for the authoritative answer.

Only this file knows Didit's words ("Approved", "Kyc Expired", ...). Everything
else sees KycSessionState / KycCheckStatus.
"""

import json
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import httpx
from pydantic import SecretStr

from app.providers.signatures import hmac_hex, signatures_match
from app.providers.types import (
    IdentifierType,
    InvalidWebhookSignature,
    KycCheckStatus,
    KycDeclineReason,
    KycResult,
    KycSession,
    KycSessionState,
    ProviderError,
    VerifiedIdentity,
    WebhookEvent,
    WebhookEventType,
    WebhookNotConfigured,
)
from app.providers.verification import VerificationProvider

DIDIT_BASE_URL = "https://verification.didit.me"

# Didit rejects nothing itself; WE reject webhooks older than 5 minutes so a
# captured request can't be replayed later.
MAX_WEBHOOK_AGE_SECONDS = 300

# Didit's exact (case-sensitive) session statuses -> our provider-neutral state.
STATE_MAP: dict[str, KycSessionState] = {
    "Not Started": KycSessionState.OPEN,
    "In Progress": KycSessionState.OPEN,
    "Awaiting User": KycSessionState.NEEDS_USER_ACTION,
    "Resubmitted": KycSessionState.NEEDS_USER_ACTION,
    "In Review": KycSessionState.IN_REVIEW,
    "Approved": KycSessionState.APPROVED,
    "Declined": KycSessionState.REJECTED,
    "Abandoned": KycSessionState.CLOSED,
    "Expired": KycSessionState.CLOSED,
    "Kyc Expired": KycSessionState.APPROVAL_EXPIRED,
}


SESSION_WEBHOOK_TYPES = ("status.updated", "data.updated")


def map_state(didit_status: str) -> KycSessionState | None:
    """None for a status we don't know: the caller ignores it instead of guessing."""
    return STATE_MAP.get(didit_status)


def map_status(didit_status: str) -> KycCheckStatus:
    """The Scope's four-value status. Unknown words count as "pending", never "approved"."""
    state = map_state(didit_status)
    return state.check_status if state else KycCheckStatus.PENDING


def _items(decision: dict[str, Any], plural: str, singular: str) -> list[dict[str, Any]]:
    """Didit v3 uses lists ("liveness_checks"); v2 used one object ("liveness"). Accept both."""
    value = decision.get(plural)
    if value is None:
        value = decision.get(singular)
    if isinstance(value, dict):
        value = [value]
    return [item for item in value or [] if isinstance(item, dict)]


def classify_decline(decision: Any) -> tuple[KycSessionState, KycDeclineReason]:
    """For a "Declined" session: was it the BVN/NIN lookup (fixable, retry) or the person (rejected)?

    In a Simple Didit workflow every lookup failure is locked to "Declined", so the
    overall status alone can't tell "typo in the NIN" from "failed the liveness check".
    The decision's per-step results can. We read ONLY status/outcome/result fields here:
    the lookup's comparison rows also hold the number the user typed, which we never copy.
    """
    if not isinstance(decision, dict):
        return KycSessionState.REJECTED, KycDeclineReason.OTHER

    # 1. The person: a failed liveness or face match is a real rejection.
    if any(item.get("status") == "Declined" for item in _items(decision, "liveness_checks", "liveness")):
        return KycSessionState.REJECTED, KycDeclineReason.LIVENESS_FAILED
    if any(item.get("status") == "Declined" for item in _items(decision, "face_matches", "face_match")):
        return KycSessionState.REJECTED, KycDeclineReason.FACE_MISMATCH

    # 2. The lookup: Didit's documented outcomes are match, partial_match, no_match,
    #    provider_error and format_rejected.
    for item in _items(decision, "id_verifications", "id_verification"):
        lookup = item.get("id_lookup")
        if not isinstance(lookup, dict):
            continue
        outcome = lookup.get("outcome")
        if outcome == "provider_error" or (outcome is None and lookup.get("source_errors")):
            return KycSessionState.LOOKUP_FAILED, KycDeclineReason.PROVIDER_UNAVAILABLE
        if outcome == "partial_match":
            return KycSessionState.LOOKUP_FAILED, KycDeclineReason.DETAILS_MISMATCH
        if outcome == "no_match":
            rows = [row for row in lookup.get("comparison") or [] if isinstance(row, dict)]
            number_found = any(
                row.get("field") == "identification_number" and row.get("result") == "match" for row in rows
            )
            # The number exists in the register, but the name/date of birth didn't match it.
            reason = KycDeclineReason.DETAILS_MISMATCH if number_found else KycDeclineReason.ID_NOT_FOUND
            return KycSessionState.LOOKUP_FAILED, reason
        if outcome == "format_rejected":
            return KycSessionState.LOOKUP_FAILED, KycDeclineReason.ID_NOT_FOUND

    # 3. Anything else (age limit, fraud signals, a sandbox simulation without details).
    return KycSessionState.REJECTED, KycDeclineReason.OTHER


def resolve_state(didit_status: str, decision: Any) -> tuple[KycSessionState | None, KycDeclineReason | None]:
    """Didit status + decision -> our state, and a reason when declined."""
    state = map_state(didit_status)
    if state is KycSessionState.REJECTED:
        return classify_decline(decision)
    return state, None


_NUMBER_KEYS = ("identification_number", "document_number", "personal_number")


def _id_type_from(text: Any) -> IdentifierType | None:
    value = str(text or "").lower()
    if "bvn" in value:
        return IdentifierType.BVN
    if "nin" in value or "national" in value:
        return IdentifierType.NIN
    return None


def extract_identity(decision: dict[str, Any]) -> VerifiedIdentity | None:
    """Find the verified BVN/NIN in a Didit decision. Only APPROVED lookups count."""
    expected_type = _id_type_from((decision.get("expected_details") or {}).get("identification_number_type"))
    for lookup in _items(decision, "database_validations", "database_validation"):
        if lookup.get("status") != "Approved":
            continue
        for check in lookup.get("validations") or []:
            if not isinstance(check, dict):
                continue
            source = check.get("source_data") or {}
            number = next((str(source[k]) for k in _NUMBER_KEYS if source.get(k)), None)
            id_type = _id_type_from(check.get("service_id")) or expected_type
            if number and id_type and number.isdigit():
                return VerifiedIdentity(id_type=id_type, number=number)
        screened = lookup.get("screened_data") or {}
        number = next((str(screened[k]) for k in _NUMBER_KEYS if screened.get(k)), None)
        if number and expected_type and number.isdigit():
            return VerifiedIdentity(id_type=expected_type, number=number)
    return None


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _whole_floats_to_int(value: Any) -> Any:
    """Didit's canonical JSON writes 5.0 as 5; we must do the same to match the signature."""
    if isinstance(value, dict):
        return {k: _whole_floats_to_int(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_whole_floats_to_int(v) for v in value]
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def canonical_json(payload: Any) -> bytes:
    return json.dumps(_whole_floats_to_int(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


class DiditVerificationProvider(VerificationProvider):
    name = "didit"

    def __init__(
        self,
        webhook_secret: SecretStr | None = None,
        api_key: SecretStr | None = None,
        workflow_id: str | None = None,
        base_url: str = DIDIT_BASE_URL,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._webhook_secret = webhook_secret
        self._api_key = api_key
        self._workflow_id = workflow_id
        self._base_url = base_url
        self._transport = transport  # tests pass a fake transport; production uses the network

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        if self._api_key is None or not self._workflow_id:
            raise ProviderError("Didit API key or workflow id is not configured")
        try:
            async with httpx.AsyncClient(
                base_url=self._base_url,
                headers={"x-api-key": self._api_key.get_secret_value()},
                timeout=20,
                transport=self._transport,
            ) as client:
                return await client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise ProviderError("Didit could not be reached") from exc

    @staticmethod
    def _json(response: httpx.Response) -> dict[str, Any]:
        if not response.headers.get("content-type", "").startswith("application/json"):
            return {}
        body = response.json()
        return body if isinstance(body, dict) else {}

    async def start_kyc(
        self,
        user_reference: str,
        country: str,
        *,
        id_type: IdentifierType | None = None,
        callback_url: str | None = None,
    ) -> KycSession:
        payload: dict[str, Any] = {
            "workflow_id": self._workflow_id,
            # Our internal user id (a random UUID): links the result to the user without
            # sending Didit any personal data, and lets Didit resume an unfinished session.
            "vendor_data": user_reference,
            "metadata": {"country": country.upper()},
        }
        if id_type is not None:
            # Didit documents this Nigeria-only field as a label: it is not compared,
            # so it can't fail a verification. The number itself is typed on Didit's page.
            payload["expected_details"] = {"identification_number_type": id_type.value.upper()}
        if callback_url:
            payload["callback"] = callback_url  # where Didit sends the user's browser afterwards

        response = await self._request("POST", "/v3/session/", json=payload)
        body = self._json(response)
        state = map_state(str(body.get("status", "")))
        if response.status_code != 201 or not body.get("session_id") or not body.get("url") or state is None:
            # Only the status code goes in the error: Didit's body could echo our request.
            raise ProviderError(f"Didit session creation failed (HTTP {response.status_code})")
        return KycSession(
            provider=self.name,
            provider_session_id=str(body["session_id"]),
            hosted_url=str(body["url"]),
            state=state,
            provider_status=str(body["status"]),
            expires_at=_parse_iso(body.get("expires_at")),
        )

    async def get_status(self, provider_session_id: str) -> KycResult:
        response = await self._request("GET", f"/v3/session/{provider_session_id}/decision/")
        body = self._json(response)
        raw_status = str(body.get("status", ""))
        # The decision endpoint's body IS the decision (id_verifications, liveness_checks, ...).
        state, reason = resolve_state(raw_status, body)
        if response.status_code != 200 or state is None:
            raise ProviderError(f"Didit decision lookup failed (HTTP {response.status_code})")
        # The decision also holds the person's name, date of birth and ID details.
        # We read the status and our own reference only, and keep nothing else.
        return KycResult(
            provider=self.name,
            provider_session_id=provider_session_id,
            state=state,
            provider_status=raw_status,
            user_reference=body.get("vendor_data"),
            reason=reason,
        )

    async def get_verified_identity(self, provider_session_id: str) -> VerifiedIdentity | None:
        """Read the BVN/NIN that Didit's Nigeria database lookup verified (stage 5, salary account).

        The number is in decision.database_validations[].validations[].source_data.identification_number
        (or the screened input). Didit's sandbox SIMULATE leaves database_validations empty, so
        simulated approvals return None here. The number is returned to the caller in memory
        only; nothing in this method logs or stores it.
        """
        response = await self._request("GET", f"/v3/session/{provider_session_id}/decision/")
        if response.status_code != 200:
            raise ProviderError(f"Didit decision lookup failed (HTTP {response.status_code})")
        return extract_identity(self._json(response))

    @staticmethod
    def _is_session_event(payload: dict[str, Any]) -> bool:
        # Didit also sends other event types (investigator reports, transactions...).
        # Only session status/data events carry a verification result we act on.
        return bool(payload.get("session_id")) and payload.get("webhook_type") in (None, *SESSION_WEBHOOK_TYPES)

    def handle_webhook(self, headers: Mapping[str, str], raw_body: bytes) -> WebhookEvent:
        if self._webhook_secret is None:
            raise WebhookNotConfigured("Didit webhook secret is not configured")

        timestamp = headers.get("x-timestamp", "")
        if not timestamp.isdigit() or abs(int(time.time()) - int(timestamp)) > MAX_WEBHOOK_AGE_SECONDS:
            raise InvalidWebhookSignature("Missing or stale timestamp")

        try:
            payload = json.loads(raw_body)
        except ValueError as exc:
            raise InvalidWebhookSignature("Body is not valid JSON") from exc

        secret = self._webhook_secret.get_secret_value().encode()
        # Preferred: X-Signature-V2 over canonical JSON. Fallback: X-Signature over raw bytes.
        # The deprecated X-Signature-Simple only covers the envelope (not the decision),
        # so we do not accept it. During secret rotation Didit also sends "-Previous" headers.
        v2_expected = hmac_hex(secret, canonical_json(payload), "sha256")
        raw_expected = hmac_hex(secret, raw_body, "sha256")
        verified = any(
            signatures_match(headers.get(name), v2_expected) for name in ("x-signature-v2", "x-signature-v2-previous")
        ) or any(signatures_match(headers.get(name), raw_expected) for name in ("x-signature", "x-signature-previous"))
        if not verified:
            raise InvalidWebhookSignature("Didit signature mismatch")

        raw_status = str(payload.get("status", ""))
        state, reason = resolve_state(raw_status, payload.get("decision"))
        created = payload.get("created_at") or payload.get("timestamp")
        occurred_at = datetime.fromtimestamp(created, UTC) if isinstance(created, int | float) else None
        return WebhookEvent(
            provider=self.name,
            type=WebhookEventType.KYC_UPDATED if self._is_session_event(payload) else WebhookEventType.IGNORED,
            # event_id stays the same across Didit's retries, so it identifies duplicates.
            dedupe_key=str(payload.get("event_id") or f"{payload.get('session_id')}:{raw_status}:{created}"),
            occurred_at=occurred_at,
            data={
                "session_id": payload.get("session_id"),
                "vendor_data": payload.get("vendor_data"),  # our internal user id, not PII
                "provider_status": raw_status,
                "status": map_status(raw_status).value,
                # None for a status we don't recognise: the KYC service then ignores the event.
                "state": state.value if state else None,
                "reason": reason.value if reason else None,
                "webhook_type": payload.get("webhook_type"),
                "environment": payload.get("environment"),
            },
        )
