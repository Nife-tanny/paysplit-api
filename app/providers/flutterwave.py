"""Flutterwave adapter (test mode). Chosen on Dec 9 for salary accounts and payouts.

Stage 0 status: only the account-name lookup is implemented, so it is ready to
switch on (ACCOUNT_LOOKUP_PROVIDER=flutterwave) if Flutterwave's test lookup
recovers. The PaymentProvider adapter (virtual accounts, transfers, webhooks)
is built in stages 5 and 7.

Important: Flutterwave amounts are in NAIRA (major units). PaySplit stores kobo,
so the payment adapter will convert at this boundary only.
"""

import httpx
from pydantic import SecretStr

from app.providers.account_lookup import AccountLookupUnavailable, AccountNameResolver, AccountNotFound
from app.providers.types import ResolvedAccount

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
            return ResolvedAccount(account_name=name, account_number=account_number, bank_code=bank_code)
        # Flutterwave answers 400 when the account can't be resolved; 5xx/429 mean "try later".
        if response.status_code == 400:
            raise AccountNotFound("Account could not be resolved")
        raise AccountLookupUnavailable(f"Flutterwave lookup failed (HTTP {response.status_code})")
