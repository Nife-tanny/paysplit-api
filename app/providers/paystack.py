"""Paystack adapter for the PaymentProvider port.

Stage 0 status:
- handle_webhook is real: it verifies Paystack's signature and normalizes the
  event, so the deployed /webhooks/paystack probe can prove delivery works.
- Everything else is an interface stub. The sandbox check found that this
  Paystack test account can list banks, resolve account names, create
  transfer recipients and take test-card pay-ins, but is blocked from
  dedicated virtual accounts and transfers ("starter business"). See
  docs/stage-0-risk-check.md and the open decision in docs/decisions.md.
"""

import json
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from pydantic import SecretStr

from app.providers.payments import PaymentProvider
from app.providers.signatures import hmac_hex, signatures_match
from app.providers.types import (
    Bank,
    CollectionAccount,
    InvalidWebhookSignature,
    ResolvedAccount,
    TransferRequest,
    TransferResult,
    WebhookEvent,
    WebhookEventType,
    WebhookNotConfigured,
)

SIGNATURE_HEADER = "x-paystack-signature"
TRANSFER_EVENTS = {"transfer.success", "transfer.failed", "transfer.reversed"}


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


class PaystackPaymentProvider(PaymentProvider):
    name = "paystack"

    def __init__(self, secret_key: SecretStr | None = None) -> None:
        self._secret_key = secret_key

    async def create_collection_account(
        self, user_reference: str, first_name: str, last_name: str, email: str, phone: str
    ) -> CollectionAccount:
        raise NotImplementedError("Built in stage 5")

    async def list_banks(self) -> list[Bank]:
        raise NotImplementedError("Built in stage 4")

    async def resolve_account(self, account_number: str, bank_code: str) -> ResolvedAccount:
        raise NotImplementedError("Built in stage 4")

    async def create_recipient(self, account_name: str, account_number: str, bank_code: str) -> str:
        raise NotImplementedError("Built in stage 4")

    async def transfer(self, request: TransferRequest) -> TransferResult:
        raise NotImplementedError("Built in stage 7")

    async def verify_transfer(self, reference: str) -> TransferResult:
        raise NotImplementedError("Built in stage 7")

    def handle_webhook(self, headers: Mapping[str, str], raw_body: bytes) -> WebhookEvent:
        """Paystack signs the raw body with HMAC-SHA512 using our secret key."""
        if self._secret_key is None:
            # Fail closed: without a key we cannot tell real events from forged ones.
            raise WebhookNotConfigured("Paystack secret key is not configured")
        expected = hmac_hex(self._secret_key.get_secret_value().encode(), raw_body, "sha512")
        if not signatures_match(headers.get(SIGNATURE_HEADER), expected):
            raise InvalidWebhookSignature("Paystack signature mismatch")

        payload = json.loads(raw_body)
        event = str(payload.get("event", ""))
        data = payload.get("data") or {}
        # Keep only non-PII fields. Customer emails, card details, etc. are dropped here.
        safe = {
            "event": event,
            "reference": data.get("reference"),
            "amount_minor": data.get("amount"),
            "currency": data.get("currency"),
            "status": data.get("status"),
            "channel": data.get("channel"),
        }
        if event == "charge.success":
            event_type = WebhookEventType.PAYIN_CONFIRMED
        elif event in TRANSFER_EVENTS:
            event_type = WebhookEventType.TRANSFER_UPDATED
        else:
            event_type = WebhookEventType.IGNORED
        return WebhookEvent(
            provider=self.name,
            type=event_type,
            # Paystack can send the same event more than once; event + id identifies it.
            dedupe_key=f"{event}:{data.get('id') or data.get('reference')}",
            occurred_at=_parse_time(data.get("paid_at") or data.get("updated_at") or data.get("created_at")),
            data=safe,
        )
