"""The payments port: what PaySplit needs from any payment provider."""

from abc import ABC, abstractmethod
from collections.abc import Mapping

from app.providers.types import (
    Bank,
    CollectionAccount,
    Money,
    PayinResult,
    TransferRequest,
    TransferResult,
    VerifiedIdentity,
    WebhookEvent,
)


class PaymentProvider(ABC):
    """Implemented by each payment adapter.

    Account-name lookup is NOT here: it has its own port (account_lookup.py) so it
    can use a different provider from payouts.
    """

    name: str

    @property
    def is_test_mode(self) -> bool:
        """True when connected with sandbox/test keys. Sandbox-only shortcuts check this."""
        return False

    # --- Pay-in (salary collection) ---
    @abstractmethod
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
        """Provision the user's dedicated salary account (FR-07).

        `reference` is ours and unique per attempt; payments into the account carry it back,
        which is how a pay-in is matched to the user. `identity.number` must never be logged.
        """

    @abstractmethod
    async def verify_payin(self, provider_transaction_id: str) -> PayinResult:
        """Ask the provider for the true state of an incoming payment. Never trust a webhook body alone."""

    @abstractmethod
    async def find_payin(self, reference: str) -> PayinResult | None:
        """Look up an incoming payment by OUR reference (None if the provider has no such payment yet)."""

    @abstractmethod
    async def create_payin_charge(self, reference: str, amount: Money, email: str) -> str:
        """Start a test-mode pay-in (admin salary pay-in, FR-32). Returns the provider's reference."""

    # --- Beneficiaries ---
    @abstractmethod
    async def list_banks(self) -> list[Bank]:
        """Banks a beneficiary can be paid at."""

    @abstractmethod
    async def create_recipient(self, account_name: str, account_number: str, bank_code: str) -> str:
        """Register the beneficiary with the provider; returns the provider's recipient code."""

    # --- Payouts ---
    @abstractmethod
    async def transfer(self, request: TransferRequest) -> TransferResult:
        """Send money. Must be safe to call again with the same reference (no double payment)."""

    @abstractmethod
    async def verify_transfer(self, reference: str) -> TransferResult:
        """Ask the provider for the true status. Always called before retrying an uncertain transfer."""

    # --- Webhooks ---
    @abstractmethod
    def handle_webhook(self, headers: Mapping[str, str], raw_body: bytes) -> WebhookEvent:
        """Verify the signature on the RAW body, then return a normalized event."""
