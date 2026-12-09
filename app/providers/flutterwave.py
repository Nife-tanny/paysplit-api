"""Flutterwave adapter (test mode). Chosen on Dec 9 for salary accounts and payouts.

Status:
- Account-name lookup: real (stage 0), the ACTIVE lookup since stage 4 (Paystack is the fallback).
- PaymentProvider: list_banks is real (stage 4, used by GET /v1/banks and to check bank codes).
  Virtual accounts and webhooks arrive in stage 5, transfers in stage 7.

Important: Flutterwave amounts are in NAIRA (major units). PaySplit stores kobo,
so the payment adapter will convert at this boundary only.
"""

from collections.abc import Mapping

import httpx
from pydantic import SecretStr

from app.providers.account_lookup import AccountLookupUnavailable, AccountNameResolver, AccountNotFound
from app.providers.payments import PaymentProvider
from app.providers.types import (
    Bank,
    CollectionAccount,
    ProviderError,
    ResolvedAccount,
    TransferRequest,
    TransferResult,
    WebhookEvent,
)

FLUTTERWAVE_BASE_URL = "https://api.flutterwave.com/v3"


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

    def __init__(self, secret_key: SecretStr | None, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._secret_key = secret_key
        self._transport = transport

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

    async def create_collection_account(
        self, user_reference: str, first_name: str, last_name: str, email: str, phone: str
    ) -> CollectionAccount:
        raise NotImplementedError("Built in stage 5")

    async def create_recipient(self, account_name: str, account_number: str, bank_code: str) -> str:
        # Flutterwave transfers take the bank code + account number directly, so no recipient
        # object is needed before paying (stage 7 decides whether to use saved beneficiaries).
        raise NotImplementedError("Built in stage 7")

    async def transfer(self, request: TransferRequest) -> TransferResult:
        raise NotImplementedError("Built in stage 7")

    async def verify_transfer(self, reference: str) -> TransferResult:
        raise NotImplementedError("Built in stage 7")

    def handle_webhook(self, headers: Mapping[str, str], raw_body: bytes) -> WebhookEvent:
        raise NotImplementedError("Built in stage 5")
