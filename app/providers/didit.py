"""Didit adapter for the VerificationProvider port (Nigeria: BVN/NIN lookup + liveness).

Flow (built in stage 3):
1. start_kyc: POST https://verification.didit.me/v3/session/ with our workflow id
   and our internal user id as `vendor_data`. Didit returns a hosted `url`.
2. The user opens that URL and completes BVN/NIN + liveness on Didit's page,
   so PaySplit never handles the raw BVN/NIN or face images.
3. Didit sends a signed webhook with the decision; handle_webhook verifies it.

Stage 0 status: handle_webhook is real (signature check + status mapping) so the
deployed /webhooks/didit probe can prove delivery. start_kyc and get_status are
stubs; a real session was created by scripts/sandbox_check.py.
"""

import json
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from pydantic import SecretStr

from app.providers.signatures import hmac_hex, signatures_match
from app.providers.types import (
    InvalidWebhookSignature,
    KycCheckStatus,
    KycResult,
    KycSession,
    WebhookEvent,
    WebhookEventType,
    WebhookNotConfigured,
)
from app.providers.verification import VerificationProvider

# Didit rejects nothing itself; WE reject webhooks older than 5 minutes so a
# captured request can't be replayed later.
MAX_WEBHOOK_AGE_SECONDS = 300

# Didit's exact (case-sensitive) statuses -> our normalized provider status.
STATUS_MAP: dict[str, KycCheckStatus] = {
    "Approved": KycCheckStatus.APPROVED,
    "Declined": KycCheckStatus.REJECTED,
    "In Review": KycCheckStatus.IN_REVIEW,
}


def map_status(didit_status: str) -> KycCheckStatus:
    # Not Started, In Progress, Awaiting User, Resubmitted, Abandoned, Expired,
    # Kyc Expired are all "not decided yet" at provider level. Stage 3 turns the
    # raw value into the user-facing status (e.g. Abandoned -> Action required).
    return STATUS_MAP.get(didit_status, KycCheckStatus.PENDING)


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

    def __init__(self, webhook_secret: SecretStr | None = None) -> None:
        self._webhook_secret = webhook_secret

    async def start_kyc(self, user_reference: str, country: str) -> KycSession:
        raise NotImplementedError("Built in stage 3")

    async def get_status(self, provider_session_id: str) -> KycResult:
        raise NotImplementedError("Built in stage 3")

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
        created = payload.get("created_at") or payload.get("timestamp")
        occurred_at = datetime.fromtimestamp(created, UTC) if isinstance(created, int | float) else None
        return WebhookEvent(
            provider=self.name,
            type=WebhookEventType.KYC_UPDATED if payload.get("session_id") else WebhookEventType.IGNORED,
            # event_id stays the same across Didit's retries, so it identifies duplicates.
            dedupe_key=str(payload.get("event_id") or f"{payload.get('session_id')}:{raw_status}:{created}"),
            occurred_at=occurred_at,
            data={
                "session_id": payload.get("session_id"),
                "vendor_data": payload.get("vendor_data"),  # our internal user id, not PII
                "provider_status": raw_status,
                "status": map_status(raw_status).value,
                "webhook_type": payload.get("webhook_type"),
                "environment": payload.get("environment"),
            },
        )
