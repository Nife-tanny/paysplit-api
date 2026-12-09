"""The payments port: what PaySplit needs from any payment provider."""

from abc import ABC, abstractmethod
from collections.abc import Mapping

from app.providers.types import (
    Bank,
    CollectionAccount,
    ResolvedAccount,
    TransferRequest,
    TransferResult,
    WebhookEvent,
)


class PaymentProvider(ABC):
    """Implemented by each payment adapter."""

    name: str

    # --- Pay-in (salary collection) ---
    @abstractmethod
    async def create_collection_account(
        self, user_reference: str, first_name: str, last_name: str, email: str, phone: str
    ) -> CollectionAccount:
        """Provision the user's dedicated salary account (FR-07)."""

    # --- Beneficiaries ---
    @abstractmethod
    async def list_banks(self) -> list[Bank]:
        """Banks a beneficiary can be paid at."""

    @abstractmethod
    async def resolve_account(self, account_number: str, bank_code: str) -> ResolvedAccount:
        """Look up the account holder's name before saving a beneficiary (FR-12)."""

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
