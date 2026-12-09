"""The verification (KYC) port: what PaySplit needs from any KYC provider."""

from abc import ABC, abstractmethod
from collections.abc import Mapping

from app.providers.types import IdentifierType, KycResult, KycSession, WebhookEvent


class VerificationProvider(ABC):
    """Implemented by each KYC adapter (Didit for Nigeria in this project)."""

    name: str

    @abstractmethod
    async def start_kyc(
        self,
        user_reference: str,
        country: str,
        *,
        id_type: IdentifierType | None = None,
        callback_url: str | None = None,
    ) -> KycSession:
        """Create (or resume) a verification session and return the hosted URL the user must open.

        `user_reference` is our internal, non-PII user id, so the provider never
        needs the user's email or name to link the result back to us.
        `id_type` is the identifier the user said they will use (BVN or NIN). The
        number itself is typed on the provider's page, never sent through PaySplit.
        """

    @abstractmethod
    async def get_status(self, provider_session_id: str) -> KycResult:
        """Ask the provider for the authoritative result (used if a webhook is missed)."""

    @abstractmethod
    def handle_webhook(self, headers: Mapping[str, str], raw_body: bytes) -> WebhookEvent:
        """Verify the signature on the RAW body, then return a normalized event.

        Raises InvalidWebhookSignature if the signature is missing or wrong.
        """
