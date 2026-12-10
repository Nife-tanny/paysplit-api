"""Flutterwave v4 payouts (developer sandbox). Added Dec 9 as a second route for transfers.

Why it exists: Nife's v3 test account answers "merchant is not enabled to make transfers", so
v3 transfers can't be tested until Flutterwave support enables them. Flutterwave's separate v4
developer sandbox has its own mock transfers. This module does ONLY transfers and transfer status.
Salary accounts, pay-ins and account lookups stay on v3 (app/providers/flutterwave.py).

It is not used on its own: FlutterwavePaymentProvider hands transfer() and verify_transfer() to it
when FLUTTERWAVE_PAYOUT_API=v4. The provider name stays "flutterwave", so the payout worker, the
ledger and the webhook route don't know or care which API version sent the money.

How v4 differs from v3 (and what that means here):
- Auth: no fixed secret key. The client id + secret are exchanged for an access token that lasts
  about 10 minutes (OAuth "client credentials"). We cache it and fetch a new one shortly before
  it expires. The token call goes direct: it is a login, not a transfer call.
- Test outcomes: the X-Scenario-Key header (e.g. "scenario:successful") tells the sandbox how a
  test transfer should end. Without it a sandbox transfer stays pending forever. This is
  Flutterwave's own sandbox simulating the bank, not a mock of ours: the request still goes to
  Flutterwave, is validated, gets a real transfer id and fires a real webhook.
- References: only letters, digits and hyphens, 6 to 42 characters. Ours look like
  psout_<32 hex>[_r2], so underscores become hyphens on the wire (and back again when read).
- Idempotency: X-Idempotency-Key makes Flutterwave return the FIRST answer for a repeated key
  instead of creating a second transfer. We derive it from our reference, so a resend with the
  same reference can never pay twice (same guarantee as v3's duplicate-reference refusal).
- Status by reference: v4 documents no "find by reference" call, so verify_transfer lists recent
  transfers and matches the reference exactly. If it can't be sure, it says "unknown" (never "not
  found"), because "not found" would allow a resend.
- Amounts: NAIRA as a decimal number (e.g. 62500.50), written exactly from kobo, never via float.
"""

import base64
import hashlib
import hmac
import json
import re
import time
import uuid
from typing import Any

import httpx
from pydantic import SecretStr

from app.providers.types import (
    InvalidWebhookSignature,
    ProviderError,
    TransferNotSent,
    TransferRequest,
    TransferResult,
    TransferStatus,
    WebhookEvent,
    WebhookEventType,
    WebhookNotConfigured,
)

V4_SANDBOX_BASE_URL = "https://developersandbox-api.flutterwave.com"
V4_TOKEN_URL = "https://idp.flutterwave.com/realms/flutterwave/protocol/openid-connect/token"  # noqa: S105 (a URL)
V4_SIGNATURE_HEADER = "flutterwave-signature"

# FLUTTERWAVE_TEST_TRANSFER_MOCK -> the sandbox scenario. "none" sends no header (stays pending).
# insufficient_balance is one of Flutterwave's documented transfer failure scenarios.
SCENARIOS = {"success": "scenario:successful", "failure": "scenario:insufficient_balance", "none": None}

# v4 statuses -> ours. Upper-cased first; both the docs' NEW/SUCCESSFUL and the newer
# pending/succeeded spellings are accepted. Anything unknown stays PENDING (never guessed final).
_STATUS = {
    "NEW": TransferStatus.PENDING,
    "INITIATED": TransferStatus.PENDING,
    "PENDING": TransferStatus.PENDING,
    "PROCESSING": TransferStatus.PENDING,
    "SUCCESSFUL": TransferStatus.SUCCESS,
    "SUCCEEDED": TransferStatus.SUCCESS,
    "FAILED": TransferStatus.FAILED,
    "CANCELLED": TransferStatus.FAILED,
}

LIST_MAX_PAGES = 5  # the most recent pages only: plenty for a sandbox; beyond that we say "unknown"
TOKEN_REFRESH_MARGIN_SECONDS = 60

_WIRE_REFERENCE = re.compile(r"[A-Za-z0-9-]{6,42}")
_AMOUNT = re.compile(r"\d+\.\d{2}")
_AMOUNT_PLACEHOLDER = "__PAYSPLIT_AMOUNT__"

# Access tokens, cached per client id: {client_id: (token, unix time it stops being used)}.
# Module level because the adapter object is rebuilt for each request.
_token_cache: dict[str, tuple[str, float]] = {}


def to_wire_reference(reference: str) -> str:
    """'psout_ab12_r2' -> 'psout-ab12-r2' (v4 allows only letters, digits and hyphens)."""
    wire = reference.replace("_", "-")
    if not _WIRE_REFERENCE.fullmatch(wire):
        raise TransferNotSent("invalid_reference", "Reference doesn't fit Flutterwave v4 (6-42 letters/digits/-)")
    return wire


def from_wire_reference(wire: str) -> str:
    """'psout-ab12-r2' -> 'psout_ab12_r2'. Our references never contain hyphens, so this is exact."""
    return wire.replace("-", "_")


def idempotency_key(reference: str) -> str:
    """Letters and digits only, 12-255 long (v4 rule). Same reference -> same key, always."""
    key = re.sub(r"[^A-Za-z0-9]", "", reference)
    return key if len(key) >= 12 else (key + "0" * 12)[:12]


def body_with_amount(payload: dict[str, Any], amount_naira: str) -> bytes:
    """JSON with the placeholder string replaced by an exact decimal number (no float rounding).

    The amount comes from kobo_to_naira ("62500.50"), so the result is valid JSON.
    """
    if not _AMOUNT.fullmatch(amount_naira):
        raise ValueError("amount must look like 123.45")
    body = json.dumps(payload)
    if body.count(f'"{_AMOUNT_PLACEHOLDER}"') != 1:
        raise ValueError("payload needs exactly one amount placeholder")
    return body.replace(f'"{_AMOUNT_PLACEHOLDER}"', amount_naira).encode()


def _error_text(body: dict[str, Any]) -> str:
    """v4 errors look like {"status": "failed", "error": {"type", "code", "message"}}."""
    error = body.get("error") if isinstance(body.get("error"), dict) else {}
    parts = [str(error.get("type") or ""), str(error.get("message") or ""), str(body.get("message") or "")]
    return " ".join(part for part in parts if part).strip()


def is_duplicate_refusal(status: int, body: dict[str, Any]) -> bool:
    """True when v4 refused because the reference/request already exists (409 or a duplicate message)."""
    text = _error_text(body).lower()
    return status == 409 or "duplicate" in text or "already exist" in text or "resource_conflict" in text


class FlutterwaveV4Payouts:
    """Transfers through Flutterwave's v4 API. Built by FlutterwavePaymentProvider, never by core code."""

    def __init__(
        self,
        client_id: SecretStr | None,
        client_secret: SecretStr | None,
        *,
        base_url: str = V4_SANDBOX_BASE_URL,
        token_url: str = V4_TOKEN_URL,
        test_transfer_mock: str = "success",
        proxy_url: SecretStr | None = None,
        use_proxy: bool = True,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self._base_url = base_url.rstrip("/")
        self._token_url = token_url
        self._mock = test_transfer_mock if test_transfer_mock in SCENARIOS else "none"
        self._proxy_url = proxy_url
        self._use_proxy = use_proxy
        self._transport = transport  # tests pass a fake transport; production uses the network

    @property
    def is_sandbox(self) -> bool:
        """Scenario headers are only ever sent to the developer sandbox, never to production."""
        return "developersandbox" in self._base_url

    # --- auth -------------------------------------------------------------------------------

    async def _access_token(self) -> str:
        if self._client_id is None or self._client_secret is None:
            raise TransferNotSent(
                "provider_not_configured", "FLUTTERWAVE_V4_CLIENT_ID / FLUTTERWAVE_V4_CLIENT_SECRET are not set"
            )
        client_id = self._client_id.get_secret_value()
        cached = _token_cache.get(client_id)
        if cached and cached[1] > time.time():
            return cached[0]
        try:
            async with httpx.AsyncClient(timeout=30, transport=self._transport) as client:
                response = await client.post(
                    self._token_url,
                    data={
                        "client_id": client_id,
                        "client_secret": self._client_secret.get_secret_value(),
                        "grant_type": "client_credentials",
                    },
                )
        except httpx.HTTPError:
            # No token = no transfer call was made, so nothing can have been created.
            raise TransferNotSent("provider_auth_unreachable", "Could not reach Flutterwave's login server") from None
        try:
            body = response.json()
        except ValueError:
            body = {}
        token = body.get("access_token") if isinstance(body, dict) else None
        if response.status_code != 200 or not token:
            raise TransferNotSent("provider_auth_failed", f"Flutterwave v4 login failed (HTTP {response.status_code})")
        expires_in = int(body.get("expires_in") or 600)
        _token_cache[client_id] = (token, time.time() + max(expires_in - TOKEN_REFRESH_MARGIN_SECONDS, 30))
        return token

    # --- the transfer HTTP client -----------------------------------------------------------

    def client_options(self) -> dict[str, Any]:
        """Through Fixie by default (same rule as v3); direct only if FLUTTERWAVE_V4_USE_PROXY=false."""
        options: dict[str, Any] = {"base_url": self._base_url, "timeout": 30, "trust_env": False}
        if self._use_proxy and self._proxy_url is None:
            raise TransferNotSent(
                "proxy_not_configured",
                "FIXIE_URL is not set and FLUTTERWAVE_V4_USE_PROXY is true, so the transfer was not sent "
                "(it never falls back to a direct call).",
            )
        if self._transport is not None:
            options["transport"] = self._transport  # tests: the fake transport stands in for proxy + network
        elif self._use_proxy and self._proxy_url is not None:
            options["proxy"] = self._proxy_url.get_secret_value()
        return options

    async def _call(
        self, method: str, path: str, *, headers: dict[str, str] | None = None, **kwargs: Any
    ) -> tuple[int, dict[str, Any]]:
        options = self.client_options()  # checked BEFORE the token call: no proxy = no network at all
        token = await self._access_token()
        all_headers = {
            "Authorization": f"Bearer {token}",
            "X-Trace-Id": uuid.uuid4().hex,  # for Flutterwave support; not a secret
            **(headers or {}),
        }
        try:
            async with httpx.AsyncClient(**options) as client:
                response = await client.request(method, path, headers=all_headers, **kwargs)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ProxyError) as exc:
            raise TransferNotSent(
                "proxy_or_network_unreachable", f"Could not reach Flutterwave v4 ({type(exc).__name__})"
            ) from None
        except httpx.HTTPError as exc:
            raise ProviderError(f"No answer from Flutterwave v4 for a transfer call ({type(exc).__name__})") from None
        if response.status_code == 401:
            _token_cache.pop(self._client_id.get_secret_value() if self._client_id else "", None)
        try:
            body = response.json()
        except ValueError:
            body = {}
        return response.status_code, body if isinstance(body, dict) else {}

    # --- mapping ----------------------------------------------------------------------------

    def _result(self, reference: str, data: dict[str, Any]) -> TransferResult:
        # Imported here to avoid a circular import (flutterwave.py imports this module).
        from app.providers.flutterwave import naira_to_kobo

        provider_status = str(data.get("status") or "").upper()
        status = _STATUS.get(provider_status, TransferStatus.PENDING)
        fee = data.get("fee")
        if isinstance(fee, dict):
            fee = fee.get("value")
        message = str(data.get("complete_message") or data.get("message") or data.get("status_reason") or "")
        return TransferResult(
            reference=reference,
            status=status,
            provider_status=provider_status or "UNKNOWN",
            provider_transfer_id=str(data["id"]) if data.get("id") is not None else None,
            fee_kobo=naira_to_kobo(fee) if isinstance(fee, int | float | str) and fee != "" else None,
            failure_reason=(message.strip()[:200] or provider_status) if status is TransferStatus.FAILED else None,
        )

    # --- the two operations -----------------------------------------------------------------

    async def transfer(self, request: TransferRequest, amount_naira: str) -> TransferResult:
        """POST /direct-transfers: recipient bank details inline, no separate recipient object."""
        if request.amount.currency != "NGN":
            raise TransferNotSent("currency_not_supported", "Only NGN transfers are supported")
        wire = to_wire_reference(request.reference)
        payload = {
            "action": "instant",
            "type": "bank",
            "reference": wire,
            "narration": request.narration[:100],
            "payment_instruction": {
                "source_currency": "NGN",
                "destination_currency": "NGN",
                "amount": {"applies_to": "destination_currency", "value": _AMOUNT_PLACEHOLDER},
                "recipient": {"bank": {"account_number": request.account_number, "code": request.bank_code}},
            },
        }
        headers = {"content-type": "application/json", "X-Idempotency-Key": idempotency_key(request.reference)}
        scenario = SCENARIOS[self._mock] if self.is_sandbox else None
        if scenario:
            headers["X-Scenario-Key"] = scenario
        status, body = await self._call(
            "POST", "/direct-transfers", content=body_with_amount(payload, amount_naira), headers=headers
        )
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        if status in (200, 201) and body.get("status") == "success" and data:
            return self._result(request.reference, data)
        text = _error_text(body)
        if "whitelist" in text.lower():
            raise TransferNotSent("ip_not_whitelisted", "Flutterwave v4 refused the call: IP whitelisting")
        if is_duplicate_refusal(status, body):
            # It already exists: never "failed", always "go and check".
            raise ProviderError("Flutterwave v4 already has this reference; its status must be checked")
        if status == 401:
            raise TransferNotSent("provider_auth_failed", "Flutterwave v4 rejected the access token")
        if 400 <= status < 500 and status != 429:
            raise TransferNotSent("rejected_by_provider", f"Flutterwave v4 refused the transfer: {text[:150]}")
        raise ProviderError(f"Flutterwave v4 transfer call failed (HTTP {status})")

    async def verify_transfer(self, reference: str) -> TransferResult | None:
        """Find OUR reference among recent transfers, newest first, page by page.

        None ("Flutterwave has no such transfer") only when we reached the end of the list. If the
        list is longer than we are willing to read, the answer is "unknown" (ProviderError), which
        never allows a resend. Even a wrong None would be safe: the resend reuses the reference and
        the idempotency key, so Flutterwave returns the first transfer instead of making a second.
        """
        wire = to_wire_reference(reference)
        first_page_size = 0
        for page in range(1, LIST_MAX_PAGES + 1):
            status, body = await self._call("GET", "/transfers", params={"page": page})
            if status != 200 or body.get("status") != "success":
                if "whitelist" in _error_text(body).lower():
                    raise TransferNotSent("ip_not_whitelisted", "Flutterwave v4 refused the call: IP whitelisting")
                raise ProviderError(f"Flutterwave v4 transfer list failed (HTTP {status})")
            items = body.get("data") or []
            if isinstance(items, dict):
                items = [items]
            for item in items:
                if isinstance(item, dict) and item.get("reference") == wire:
                    return self._result(reference, item)
            if page == 1:
                first_page_size = len(items)
            if not items or len(items) < first_page_size:
                return None  # a short (or empty) page is the end of the list
        raise ProviderError("Too many recent Flutterwave v4 transfers to be sure; check again later")

    def setup(self) -> dict[str, str | bool]:
        """Non-secret facts for GET /v1/admin/payouts/setup."""
        if self._use_proxy:
            route = "fixie_proxy" if self._proxy_url is not None else "refused_no_proxy"
        else:
            route = "direct"
        return {
            "payout_api": "v4",
            "v4_credentials_configured": self._client_id is not None and self._client_secret is not None,
            "v4_sandbox": self.is_sandbox,
            "transfer_route": route,
            "test_transfer_mock": self._mock if self.is_sandbox else "off_not_sandbox",
        }


def parse_v4_webhook(secret_hash: SecretStr | None, signature: str, raw_body: bytes) -> WebhookEvent:
    """v4 webhook: base64(HMAC-SHA256(secret hash, raw body)) in the flutterwave-signature header.

    Unlike v3's verif-hash (the secret itself, sent as is), this proves the body wasn't changed.
    The body is still only a hint: the payout service asks Flutterwave for the status itself.
    """
    if secret_hash is None:
        raise WebhookNotConfigured("FLUTTERWAVE_V4_SECRET_HASH is not configured")
    expected = base64.b64encode(
        hmac.new(secret_hash.get_secret_value().encode(), raw_body, hashlib.sha256).digest()
    ).decode()
    if not signature or not hmac.compare_digest(signature.encode(), expected.encode()):
        raise InvalidWebhookSignature("Flutterwave v4 signature mismatch")
    try:
        payload = json.loads(raw_body)
    except ValueError as exc:
        raise InvalidWebhookSignature("Flutterwave v4 webhook body is not JSON") from exc
    event = str(payload.get("type") or payload.get("event") or "")
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    reference = data.get("reference")
    is_transfer = event.startswith("transfer.")
    safe = {
        "event": event,
        "transaction_id": str(data.get("id")) if data.get("id") is not None else None,
        "reference": from_wire_reference(reference) if is_transfer and isinstance(reference, str) else None,
        "status": str(data.get("status") or "").lower() or None,
    }
    return WebhookEvent(
        provider="flutterwave",
        type=WebhookEventType.TRANSFER_UPDATED if is_transfer else WebhookEventType.IGNORED,
        dedupe_key=f"v4:{event}:{data.get('id')}:{safe['status']}",
        occurred_at=None,
        data=safe,
    )
