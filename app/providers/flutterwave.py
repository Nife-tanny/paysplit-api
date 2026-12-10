"""Flutterwave adapter (test mode). Chosen on Dec 9 for salary accounts and payouts.

Status:
- Account-name lookup: real (stage 0), the ACTIVE lookup since stage 4 (Paystack is the fallback).
- PaymentProvider: list_banks (stage 4); static virtual accounts, pay-in verify, test pay-in
  charges and the webhook (stage 5); transfers and transfer status (stage 7).
- Payouts can be sent through v3 (this file) or Flutterwave's v4 developer sandbox
  (flutterwave_v4.py), chosen by FLUTTERWAVE_PAYOUT_API. Everything else always uses v3.

Transfers go through the Fixie proxy, and ONLY transfers (Nife's decision, stage 7):
Flutterwave accepts transfer calls only from whitelisted IP addresses, and Render's outgoing IPs
aren't fixed. Fixie gives us fixed IPs to whitelist. Its free plan has 500 requests a month, so
every other call (banks, lookups, virtual accounts, pay-ins) goes direct. If FIXIE_URL is missing,
transfer calls raise TransferNotSent("proxy_not_configured") and never go direct.

Important: Flutterwave amounts are in NAIRA (major units). PaySplit stores kobo,
so the payment adapter will convert at this boundary only.
"""

import hashlib
import hmac
import json
import re
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx
from pydantic import SecretStr

from app.providers.account_lookup import AccountLookupUnavailable, AccountNameResolver, AccountNotFound
from app.providers.flutterwave_v4 import V4_SIGNATURE_HEADER, FlutterwaveV4Payouts, parse_v4_webhook
from app.providers.payments import PaymentProvider
from app.providers.types import (
    Bank,
    CollectionAccount,
    IdentifierType,
    InvalidWebhookSignature,
    MalformedWebhook,
    Money,
    PayinNotFound,
    PayinResult,
    PayinStatus,
    ProviderError,
    ResolvedAccount,
    TransferNotSent,
    TransferRequest,
    TransferResult,
    TransferStatus,
    VerifiedIdentity,
    WebhookEvent,
    WebhookEventType,
    WebhookNotConfigured,
)

FLUTTERWAVE_BASE_URL = "https://api.flutterwave.com/v3"
SIGNATURE_HEADER = "verif-hash"


def naira_to_kobo(value: Any) -> int:
    """Flutterwave sends NAIRA as JSON numbers (1500.5). Convert exactly, through Decimal, never float maths.

    Raises ProviderError for anything that isn't a whole number of kobo (e.g. 10.001).
    """
    try:
        kobo = Decimal(str(value)) * 100
    except (InvalidOperation, ValueError) as exc:
        raise ProviderError("Flutterwave sent an amount that isn't a number") from exc
    if kobo != kobo.to_integral_value() or kobo < 0:
        raise ProviderError("Flutterwave sent an amount that isn't a whole number of kobo")
    return int(kobo)


def kobo_to_naira(amount_kobo: int) -> str:
    """5000050 -> '50000.50' (a string, so no float rounding on the way out)."""
    naira, kobo = divmod(amount_kobo, 100)
    return f"{naira}.{kobo:02d}"


_PAYIN_STATUS = {"successful": PayinStatus.SUCCESS, "failed": PayinStatus.FAILED, "cancelled": PayinStatus.FAILED}

# Flutterwave's transfer statuses -> ours. NEW and PENDING both mean "queued, not final yet".
_TRANSFER_STATUS = {
    "NEW": TransferStatus.PENDING,
    "PENDING": TransferStatus.PENDING,
    "SUCCESSFUL": TransferStatus.SUCCESS,
    "FAILED": TransferStatus.FAILED,
}

# Test mode only: a reference ending in one of these makes Flutterwave fake the outcome
# (developer.flutterwave.com/docs/testing). DU_1 = decide after 1 minute instead of 10.
TEST_TRANSFER_SUFFIXES = {"success": "_PMCKDU_1", "failure": "_PMCK_ST_FDU_1", "none": ""}
_MOCK_SUFFIX = re.compile(r"_PMCK(_ST_F)?(DU_\d+)?$")


def is_duplicate_reference_message(message: str) -> bool:
    """True when a v3 transfer refusal says the reference was already used."""
    lowered = message.lower()
    return "duplicate" in lowered or "already exist" in lowered


def strip_mock_suffix(reference: str) -> str:
    """'psout_ab12_PMCKDU_1' -> 'psout_ab12'. Webhooks carry the reference Flutterwave saw."""
    return _MOCK_SUFFIX.sub("", reference)


def json_with_amount(payload: dict[str, Any], amount_naira: str) -> bytes:
    """JSON body with `amount` written as an exact decimal number (e.g. 62500.50), never via a float.

    Python's json module can only write numbers from int/float, and a float could round. The
    amount string comes from kobo_to_naira (digits, a dot, two digits), which is valid JSON as is.
    """
    if not payload or not re.fullmatch(r"\d+\.\d{2}", amount_naira):
        raise ValueError("needs a non-empty payload and an amount like 123.45")
    body = json.dumps(payload)  # '{"a": 1, ...}'
    return (body[:-1] + f', "amount": {amount_naira}' + "}").encode()  # drop the last '}', add amount, close


class FlutterwaveAccountNameResolver(AccountNameResolver):
    name = "flutterwave"

    def __init__(self, secret_key: SecretStr | None, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._secret_key = secret_key
        self._transport = transport  # tests pass a fake transport; production uses the network

    async def resolve(self, account_number: str, bank_code: str) -> ResolvedAccount:
        if self._secret_key is None:
            raise AccountLookupUnavailable("Flutterwave secret key is not configured")
        headers = {"Authorization": f"Bearer {self._secret_key.get_secret_value()}"}
        try:
            async with httpx.AsyncClient(
                base_url=FLUTTERWAVE_BASE_URL, headers=headers, timeout=30, transport=self._transport
            ) as client:
                response = await client.post(
                    "/accounts/resolve", json={"account_number": account_number, "account_bank": bank_code}
                )
        except httpx.HTTPError as exc:
            raise AccountLookupUnavailable("Flutterwave could not be reached") from exc

        body = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
        name = (body.get("data") or {}).get("account_name")
        if response.status_code == 200 and name:
            return ResolvedAccount(
                account_name=name, account_number=account_number, bank_code=bank_code, provider=self.name
            )
        # Flutterwave answers 400 when the account can't be resolved; 5xx/429 mean "try later".
        if response.status_code == 400:
            raise AccountNotFound("Account could not be resolved")
        raise AccountLookupUnavailable(f"Flutterwave lookup failed (HTTP {response.status_code})")


class FlutterwavePaymentProvider(PaymentProvider):
    """Flutterwave behind the PaymentProvider port."""

    name = "flutterwave"

    def __init__(
        self,
        secret_key: SecretStr | None,
        webhook_hash: SecretStr | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        *,
        transfer_proxy_url: SecretStr | None = None,
        test_transfer_mock: str = "success",
        v4_payouts: FlutterwaveV4Payouts | None = None,
        v4_webhook_hash: SecretStr | None = None,
    ) -> None:
        self._secret_key = secret_key
        # When set (FLUTTERWAVE_PAYOUT_API=v4), transfer() and verify_transfer() go to the v4 sandbox.
        self._v4 = v4_payouts
        self._v4_webhook_hash = v4_webhook_hash
        self._webhook_hash = webhook_hash
        self._transport = transport  # tests pass a fake transport; production uses the network
        self._transfer_proxy_url = transfer_proxy_url
        self._test_transfer_mock = test_transfer_mock if test_transfer_mock in TEST_TRANSFER_SUFFIXES else "none"

    @property
    def is_test_mode(self) -> bool:
        return self._secret_key is not None and self._secret_key.get_secret_value().startswith("FLWSECK_TEST")

    def _client(self) -> httpx.AsyncClient:
        if self._secret_key is None:
            raise ProviderError("Flutterwave secret key is not configured")
        headers = {"Authorization": f"Bearer {self._secret_key.get_secret_value()}"}
        return httpx.AsyncClient(base_url=FLUTTERWAVE_BASE_URL, headers=headers, timeout=30, transport=self._transport)

    def transfer_client_options(self) -> dict[str, Any]:
        """How the transfer-only HTTP client is built: through the Fixie proxy, never direct.

        - proxy: FIXIE_URL. httpx sends a CONNECT to Fixie, which opens a tunnel to
          api.flutterwave.com from Fixie's fixed IPs. TLS still runs end to end, so Fixie can't
          read the request (or our secret key).
        - trust_env=False: ignore HTTP(S)_PROXY variables of the machine, so the route is exactly
          the one chosen here.
        Raises TransferNotSent("proxy_not_configured") when FIXIE_URL is missing.
        """
        if self._secret_key is None:
            raise TransferNotSent("provider_not_configured", "Flutterwave secret key is not configured")
        if self._transfer_proxy_url is None:
            raise TransferNotSent(
                "proxy_not_configured",
                "FIXIE_URL is not set. Flutterwave transfers must go through the static-IP proxy, "
                "so the transfer was not sent (it never falls back to a direct call).",
            )
        options: dict[str, Any] = {
            "base_url": FLUTTERWAVE_BASE_URL,
            "headers": {"Authorization": f"Bearer {self._secret_key.get_secret_value()}"},
            "timeout": 30,
            "trust_env": False,
        }
        if self._transport is not None:
            options["transport"] = self._transport  # tests: the fake transport stands in for proxy + network
        else:
            options["proxy"] = self._transfer_proxy_url.get_secret_value()
        return options

    async def _transfer_call(self, method: str, path: str, **kwargs: Any) -> tuple[int, dict[str, Any]]:
        """A transfer API call through the proxy.

        Error messages never include the proxy URL (it holds a password): `from None` drops the
        original httpx exception, and only its class name is kept.
        """
        options = self.transfer_client_options()
        try:
            async with httpx.AsyncClient(**options) as client:
                response = await client.request(method, path, **kwargs)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ProxyError) as exc:
            # The connection (to Fixie, or through it) never opened: Flutterwave got nothing.
            raise TransferNotSent(
                "proxy_or_network_unreachable", f"Could not reach Flutterwave through the proxy ({type(exc).__name__})"
            ) from None
        except httpx.HTTPError as exc:
            # Sent, but no usable answer (e.g. a read timeout): the transfer may or may not exist.
            raise ProviderError(f"No answer from Flutterwave for a transfer call ({type(exc).__name__})") from None
        try:
            body = response.json()
        except ValueError:
            body = {}
        return response.status_code, body if isinstance(body, dict) else {}

    def _wire_reference(self, reference: str) -> str:
        """The reference Flutterwave sees: ours, plus a mock suffix in test mode only."""
        if not self.is_test_mode:
            return reference
        return reference + TEST_TRANSFER_SUFFIXES[self._test_transfer_mock]

    def _transfer_result(self, reference: str, data: dict[str, Any]) -> TransferResult:
        provider_status = str(data.get("status") or "").upper()
        fee = data.get("fee")
        message = str(data.get("complete_message") or "").strip()
        status = _TRANSFER_STATUS.get(provider_status, TransferStatus.PENDING)
        return TransferResult(
            reference=reference,
            status=status,
            provider_status=provider_status or "UNKNOWN",
            provider_transfer_id=str(data["id"]) if data.get("id") is not None else None,
            fee_kobo=naira_to_kobo(fee) if fee not in (None, "") else None,
            failure_reason=(message[:200] or None) if status is TransferStatus.FAILED else None,
        )

    async def transfer(self, request: TransferRequest) -> TransferResult:
        """POST /transfers (through Fixie). Flutterwave takes bank code + account number directly.

        Flutterwave refuses a reference it has already seen, so a resend with the same reference
        after a timeout can never pay twice. That refusal (or any other unclear answer) is
        reported as "unknown" (ProviderError) so the caller checks the status first.
        """
        if self._v4 is not None:
            return await self._v4.transfer(request, kobo_to_naira(request.amount.amount_minor))
        if request.amount.currency != "NGN":
            raise TransferNotSent("currency_not_supported", "Only NGN transfers are supported")
        payload = {
            "account_bank": request.bank_code,
            "account_number": request.account_number,
            "narration": request.narration[:100],
            "currency": "NGN",
            "debit_currency": "NGN",
            "reference": self._wire_reference(request.reference),
            "beneficiary_name": request.account_name,
        }
        status, body = await self._transfer_call(
            "POST",
            "/transfers",
            content=json_with_amount(payload, kobo_to_naira(request.amount.amount_minor)),
            headers={"content-type": "application/json"},
        )
        data = body.get("data") or {}
        message = str(body.get("message") or "")
        if status == 200 and body.get("status") == "success" and data:
            return self._transfer_result(request.reference, data)
        lowered = message.lower()
        if "whitelist" in lowered:
            # Refused at the door: the calling IP (Fixie's) isn't whitelisted in the dashboard yet.
            raise TransferNotSent(
                "ip_not_whitelisted", "Flutterwave refused the call: IP whitelisting (see deploy guide)"
            )
        if is_duplicate_reference_message(message):
            raise ProviderError("Flutterwave already has this reference; its status must be checked")
        if 400 <= status < 500 and status != 429:
            # A clear refusal (invalid account, amount too small, balance too low...): nothing was created.
            raise TransferNotSent("rejected_by_provider", f"Flutterwave refused the transfer: {message[:150]}")
        raise ProviderError(f"Flutterwave transfer call failed (HTTP {status})")

    async def verify_transfer(self, reference: str) -> TransferResult | None:
        """GET /transfers?reference=... (through Fixie). None when Flutterwave has no such transfer."""
        if self._v4 is not None:
            return await self._v4.verify_transfer(reference)
        status, body = await self._transfer_call(
            "GET", "/transfers", params={"reference": self._wire_reference(reference)}
        )
        if status != 200 or body.get("status") != "success":
            if "whitelist" in str(body.get("message") or "").lower():
                raise TransferNotSent("ip_not_whitelisted", "Flutterwave refused the call: IP whitelisting")
            raise ProviderError(f"Flutterwave transfer status check failed (HTTP {status})")
        items = body.get("data") or []
        if isinstance(items, dict):
            items = [items]
        wire = self._wire_reference(reference)
        matches = [item for item in items if isinstance(item, dict) and item.get("reference") == wire]
        if not matches:
            return None
        return self._transfer_result(reference, matches[0])

    def transfer_setup(self) -> dict[str, str | bool]:
        if self._v4 is not None:
            return {
                "provider": self.name,
                **self._v4.setup(),
                "webhook_secret_configured": self._v4_webhook_hash is not None,
            }
        return {
            "provider": self.name,
            "payout_api": "v3",
            "test_mode": self.is_test_mode,
            "secret_key_configured": self._secret_key is not None,
            "transfer_proxy_configured": self._transfer_proxy_url is not None,
            "transfer_route": "fixie_proxy" if self._transfer_proxy_url is not None else "refused_no_proxy",
            "test_transfer_mock": self._test_transfer_mock if self.is_test_mode else "off_live_key",
            "webhook_secret_configured": self._webhook_hash is not None,
        }

    async def list_banks(self) -> list[Bank]:
        """Nigerian banks Flutterwave can pay (GET /banks/NG). The list has duplicates; keep the first per code."""
        try:
            async with self._client() as client:
                response = await client.get("/banks/NG")
        except httpx.HTTPError as exc:
            raise ProviderError("Flutterwave could not be reached") from exc
        if response.status_code != 200:
            raise ProviderError(f"Flutterwave bank list failed (HTTP {response.status_code})")
        banks: dict[str, Bank] = {}
        for item in response.json().get("data") or []:
            code, name = str(item.get("code") or "").strip(), str(item.get("name") or "").strip()
            if code and name and code not in banks:
                banks[code] = Bank(code=code, name=name)
        if not banks:
            raise ProviderError("Flutterwave returned an empty bank list")
        return sorted(banks.values(), key=lambda bank: bank.name.lower())

    async def _call(self, method: str, path: str, **kwargs: Any) -> tuple[int, dict[str, Any]]:
        try:
            async with self._client() as client:
                response = await client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise ProviderError("Flutterwave could not be reached") from exc
        try:
            body = response.json()
        except ValueError:
            body = {}
        return response.status_code, body if isinstance(body, dict) else {}

    async def create_collection_account(
        self,
        reference: str,
        *,
        first_name: str,
        last_name: str,
        email: str,
        phone: str,
        identity: VerifiedIdentity,
    ) -> CollectionAccount:
        """Static (permanent) virtual account: POST /virtual-account-numbers with is_permanent=true.

        Flutterwave needs the BVN or NIN by law for a permanent account. It is sent here and
        nowhere else, and is not logged (errors only carry the HTTP status). Flutterwave does NOT
        refuse a repeated tx_ref (checked Dec 9: it creates a second account), so the caller must
        make sure this runs once per user (salary_accounts row + lock).
        """
        id_field = "bvn" if identity.id_type is IdentifierType.BVN else "nin"
        status, body = await self._call(
            "POST",
            "/virtual-account-numbers",
            json={
                "email": email,
                "is_permanent": True,
                id_field: identity.number,
                "tx_ref": reference,
                "firstname": first_name,
                "lastname": last_name,
                "phonenumber": phone,
                "narration": f"{first_name} {last_name}",
            },
        )
        data = body.get("data") or {}
        if status != 200 or not data.get("account_number"):
            raise ProviderError(f"Flutterwave virtual account creation failed (HTTP {status})")
        return CollectionAccount(
            provider=self.name,
            provider_account_id=str(data.get("order_ref") or data.get("flw_ref") or ""),
            account_number=str(data["account_number"]),
            account_name=f"{first_name} {last_name}",
            bank_name=str(data.get("bank_name") or ""),
            reference=reference,
        )

    def _payin_result(self, data: dict[str, Any]) -> PayinResult:
        amount_kobo = naira_to_kobo(data.get("amount"))
        fee = data.get("app_fee")
        provider_status = str(data.get("status") or "")
        return PayinResult(
            provider=self.name,
            provider_transaction_id=str(data["id"]),
            reference=str(data["tx_ref"]) if data.get("tx_ref") else None,
            amount=Money(amount_kobo, str(data.get("currency") or "NGN")),
            fee_kobo=naira_to_kobo(fee) if fee is not None else 0,
            status=_PAYIN_STATUS.get(provider_status.lower(), PayinStatus.PENDING),
            provider_status=provider_status,
        )

    async def verify_payin(self, provider_transaction_id: str) -> PayinResult:
        """GET /transactions/{id}/verify: the authoritative amount, currency and status."""
        if not provider_transaction_id.isdigit():
            raise PayinNotFound("Flutterwave transaction ids are numeric")
        status, body = await self._call("GET", f"/transactions/{provider_transaction_id}/verify")
        data = body.get("data") or {}
        if status in (400, 404) and "no transaction" in str(body.get("message", "")).lower():
            # Seen live: HTTP 400 "No transaction was found for this id". Final, not an outage.
            raise PayinNotFound(f"Flutterwave has no transaction {provider_transaction_id}")
        if status != 200 or not data.get("id"):
            raise ProviderError(f"Flutterwave transaction verify failed (HTTP {status})")
        return self._payin_result(data)

    async def find_payin(self, reference: str) -> PayinResult | None:
        status, body = await self._call("GET", "/transactions/verify_by_reference", params={"tx_ref": reference})
        data = body.get("data") or {}
        if status == 200 and data.get("id"):
            return self._payin_result(data)
        if status in (400, 404) and "no transaction" in str(body.get("message", "")).lower():
            return None
        raise ProviderError(f"Flutterwave verify by reference failed (HTTP {status})")

    async def create_payin_charge(self, reference: str, amount: Money, email: str) -> str:
        """Test-mode bank-transfer charge: it completes by itself in ~20 s and fires charge.completed.

        Used for the admin salary pay-in (FR-32), because test mode can't simulate a transfer INTO
        a static virtual account. Our reference (tx_ref) is what links the payment to the user.
        """
        status, body = await self._call(
            "POST",
            "/charges",
            params={"type": "bank_transfer"},
            json={"tx_ref": reference, "amount": kobo_to_naira(amount.amount_minor), "email": email, "currency": "NGN"},
        )
        if status != 200 or body.get("status") != "success":
            raise ProviderError(f"Flutterwave charge failed (HTTP {status})")
        authorization = (body.get("meta") or {}).get("authorization") or {}
        return str(authorization.get("transfer_reference") or reference)

    def handle_webhook(self, headers: Mapping[str, str], raw_body: bytes) -> WebhookEvent:
        """Flutterwave puts the secret hash we chose in the dashboard in the `verif-hash` header.

        It is a shared secret, not an HMAC, so the body is NOT trusted for money: the pay-in
        service re-reads every payment from Flutterwave's verify API before crediting anyone.
        """
        v4_signature = headers.get(V4_SIGNATURE_HEADER)
        if v4_signature is not None:
            # Sent by the v4 sandbox account (payouts only). Checked with its own secret hash.
            return parse_v4_webhook(self._v4_webhook_hash, v4_signature, raw_body)
        if self._webhook_hash is None:
            raise WebhookNotConfigured("FLUTTERWAVE_SECRET_HASH is not configured")
        received = (headers.get(SIGNATURE_HEADER) or "").encode()
        # compare_digest takes the same time whatever matches, so the secret can't be guessed by timing.
        if not received or not hmac.compare_digest(received, self._webhook_hash.get_secret_value().encode()):
            raise InvalidWebhookSignature("Flutterwave verif-hash mismatch")
        # From here on the request is genuinely from Flutterwave (the hash matched), so a body we
        # can't read is recorded and acknowledged, not rejected like a forgery.
        try:
            payload = json.loads(raw_body)
        except ValueError as exc:
            raise MalformedWebhook("Flutterwave webhook body is not JSON") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("data") or {}, dict):
            raise MalformedWebhook("Flutterwave webhook body is not an event object")
        event = str(payload.get("event") or payload.get("event.type") or "")
        data = payload.get("data") or {}
        # Ids and statuses only: the payload also holds customer names, emails and account numbers.
        reference = data.get("tx_ref") or data.get("reference")
        if event == "transfer.completed" and isinstance(reference, str):
            reference = strip_mock_suffix(reference)  # back to OUR reference
        safe = {
            "event": event,
            "transaction_id": str(data.get("id")) if data.get("id") is not None else None,
            "reference": reference,
            "status": str(data.get("status") or "").lower() or None,
        }
        if event == "charge.completed":
            event_type = WebhookEventType.PAYIN_CONFIRMED
        elif event == "transfer.completed":
            event_type = WebhookEventType.TRANSFER_UPDATED
        else:
            event_type = WebhookEventType.IGNORED
        return WebhookEvent(
            provider=self.name,
            type=event_type,
            dedupe_key=_dedupe_key(event, data.get("id"), safe["status"], raw_body),
            occurred_at=_parse_time(data.get("created_at")),
            data=safe,
        )


def _dedupe_key(event: str, transaction_id: Any, status: str | None, raw_body: bytes) -> str:
    """Same event + same transaction + same status = the same delivery, however often it is re-sent.
    An event without an id falls back to a hash of the exact body, so two different id-less
    events are not mistaken for duplicates of each other."""
    if transaction_id is None:
        return f"{event}:noid:{hashlib.sha256(raw_body).hexdigest()[:32]}"
    return f"{event}:{transaction_id}:{status}"


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
