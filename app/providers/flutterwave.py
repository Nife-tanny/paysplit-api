"""Flutterwave adapter (test mode). Chosen on Dec 9 for salary accounts and payouts.

Status:
- Account-name lookup: real (stage 0), the ACTIVE lookup since stage 4 (Paystack is the fallback).
- PaymentProvider: list_banks (stage 4); static virtual accounts, pay-in verify, test pay-in
  charges and the webhook (stage 5). Transfers arrive in stage 7.

Important: Flutterwave amounts are in NAIRA (major units). PaySplit stores kobo,
so the payment adapter will convert at this boundary only.
"""

import hmac
import json
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx
from pydantic import SecretStr

from app.providers.account_lookup import AccountLookupUnavailable, AccountNameResolver, AccountNotFound
from app.providers.payments import PaymentProvider
from app.providers.types import (
    Bank,
    CollectionAccount,
    IdentifierType,
    InvalidWebhookSignature,
    Money,
    PayinResult,
    PayinStatus,
    ProviderError,
    ResolvedAccount,
    TransferRequest,
    TransferResult,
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
    """Flutterwave behind the PaymentProvider port. Methods not built yet say which stage builds them."""

    name = "flutterwave"

    def __init__(
        self,
        secret_key: SecretStr | None,
        webhook_hash: SecretStr | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._secret_key = secret_key
        self._webhook_hash = webhook_hash
        self._transport = transport

    @property
    def is_test_mode(self) -> bool:
        return self._secret_key is not None and self._secret_key.get_secret_value().startswith("FLWSECK_TEST")

    def _client(self) -> httpx.AsyncClient:
        if self._secret_key is None:
            raise ProviderError("Flutterwave secret key is not configured")
        headers = {"Authorization": f"Bearer {self._secret_key.get_secret_value()}"}
        return httpx.AsyncClient(base_url=FLUTTERWAVE_BASE_URL, headers=headers, timeout=30, transport=self._transport)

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
            raise ProviderError("Flutterwave transaction ids are numeric")
        status, body = await self._call("GET", f"/transactions/{provider_transaction_id}/verify")
        data = body.get("data") or {}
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
        if self._webhook_hash is None:
            raise WebhookNotConfigured("FLUTTERWAVE_SECRET_HASH is not configured")
        received = (headers.get(SIGNATURE_HEADER) or "").encode()
        # compare_digest takes the same time whatever matches, so the secret can't be guessed by timing.
        if not received or not hmac.compare_digest(received, self._webhook_hash.get_secret_value().encode()):
            raise InvalidWebhookSignature("Flutterwave verif-hash mismatch")
        try:
            payload = json.loads(raw_body)
        except ValueError as exc:
            raise InvalidWebhookSignature("Flutterwave webhook body is not JSON") from exc
        event = str(payload.get("event") or payload.get("event.type") or "")
        data = payload.get("data") or {}
        # Ids and statuses only: the payload also holds customer names, emails and account numbers.
        safe = {
            "event": event,
            "transaction_id": str(data.get("id")) if data.get("id") is not None else None,
            "reference": data.get("tx_ref") or data.get("reference"),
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
            dedupe_key=f"{event}:{data.get('id')}:{safe['status']}",
            occurred_at=_parse_time(data.get("created_at")),
            data=safe,
        )

    async def create_recipient(self, account_name: str, account_number: str, bank_code: str) -> str:
        # Flutterwave transfers take the bank code + account number directly, so no recipient
        # object is needed before paying (stage 7 decides whether to use saved beneficiaries).
        raise NotImplementedError("Built in stage 7")

    async def transfer(self, request: TransferRequest) -> TransferResult:
        raise NotImplementedError("Built in stage 7")

    async def verify_transfer(self, reference: str) -> TransferResult:
        raise NotImplementedError("Built in stage 7")


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
