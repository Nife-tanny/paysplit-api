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

import httpx
from pydantic import SecretStr

from app.providers.account_lookup import AccountLookupUnavailable, AccountNameResolver, AccountNotFound
from app.providers.payments import PaymentProvider
from app.providers.signatures import hmac_hex, signatures_match
from app.providers.types import (
    Bank,
    CollectionAccount,
    InvalidWebhookSignature,
    Money,
    PayinResult,
    ResolvedAccount,
    TransferRequest,
    TransferResult,
    WebhookEvent,
    WebhookEventType,
    WebhookNotConfigured,
)

PAYSTACK_BASE_URL = "https://api.paystack.co"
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

    async def create_collection_account(self, reference: str, **kwargs: Any) -> CollectionAccount:  # type: ignore[override]
        # Paystack refuses dedicated accounts for this (starter) business: Flutterwave is used instead.
        raise NotImplementedError("Paystack is not the salary account provider (see docs/decisions.md)")

    async def verify_payin(self, provider_transaction_id: str) -> PayinResult:
        raise NotImplementedError("Paystack is not the pay-in provider")

    async def find_payin(self, reference: str) -> PayinResult | None:
        raise NotImplementedError("Paystack is not the pay-in provider")

    async def create_payin_charge(self, reference: str, amount: Money, email: str) -> str:
        raise NotImplementedError("Paystack is not the pay-in provider")

    async def list_banks(self) -> list[Bank]:
        raise NotImplementedError("Built in stage 4")

    async def transfer(self, request: TransferRequest) -> TransferResult:
        # Paystack refuses payouts for Nife's unregistered test business (stage 0); Flutterwave sends them.
        raise NotImplementedError("Paystack payouts are blocked for starter businesses (docs/decisions.md)")

    async def verify_transfer(self, reference: str) -> TransferResult | None:
        raise NotImplementedError("Paystack payouts are blocked for starter businesses (docs/decisions.md)")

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


class PaystackAccountNameResolver(AccountNameResolver):
    """Account-name lookup through Paystack (GET /bank/resolve).

    Test-mode limit: only 3 lookups a day against real bank codes (fake test bank
    "001" is unlimited but can't be paid by Flutterwave). Stage 4 stores each
    successful lookup on the beneficiary so the same account is never looked up twice.
    """

    name = "paystack"

    def __init__(self, secret_key: SecretStr | None, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._secret_key = secret_key
        self._transport = transport  # tests pass a fake transport; production uses the network

    async def resolve(self, account_number: str, bank_code: str) -> ResolvedAccount:
        if self._secret_key is None:
            raise AccountLookupUnavailable("Paystack secret key is not configured")
        headers = {"Authorization": f"Bearer {self._secret_key.get_secret_value()}"}
        try:
            async with httpx.AsyncClient(
                base_url=PAYSTACK_BASE_URL, headers=headers, timeout=30, transport=self._transport
            ) as client:
                response = await client.get(
                    "/bank/resolve", params={"account_number": account_number, "bank_code": bank_code}
                )
        except httpx.HTTPError as exc:
            raise AccountLookupUnavailable("Paystack could not be reached") from exc

        body = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
        name = (body.get("data") or {}).get("account_name")
        if response.status_code == 200 and name:
            return ResolvedAccount(
                account_name=name, account_number=account_number, bank_code=bank_code, provider=self.name
            )
        # 422 = Paystack checked and the account doesn't resolve. 429 (daily test limit) and
        # 5xx mean "couldn't check": never tell the user their account is wrong in that case.
        if response.status_code in (400, 422):
            raise AccountNotFound("Account could not be resolved")
        raise AccountLookupUnavailable(f"Paystack lookup failed (HTTP {response.status_code})")
