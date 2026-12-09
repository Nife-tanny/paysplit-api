"""Normalized, provider-independent data types.

Each adapter translates its provider's own wording into these. For example
Didit says "Approved"/"Declined"/"In Review"; Paystack says "success"/
"failed"/"reversed". The core code only ever sees the values below.
"""

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any


class KycCheckStatus(StrEnum):
    """Provider-level KYC result (Scope Appendix B).

    The user-facing status from the PRD (Not started, In progress, Pending review,
    Action required, Approved, Rejected, Re-verification required) is derived
    from this in stage 3.
    """

    PENDING = "pending"
    IN_REVIEW = "in_review"
    APPROVED = "approved"
    REJECTED = "rejected"


class TransferStatus(StrEnum):
    """Transfer status (Scope Appendix B).

    SUCCESS and FAILED are final: once a transfer reaches one, a late or
    out-of-order webhook must never move it back to PENDING.
    """

    PENDING = "pending"
    SUCCESS = "success"
    FAILED = "failed"
    RETRYING = "retrying"

    @property
    def is_final(self) -> bool:
        return self in (TransferStatus.SUCCESS, TransferStatus.FAILED)


class IdentifierType(StrEnum):
    """Nigeria accepts either one: the user is not asked for both (FR-04)."""

    BVN = "bvn"
    NIN = "nin"


@dataclass(frozen=True)
class Money:
    """An amount in the currency's smallest unit (kobo for NGN). Never a float."""

    amount_minor: int
    currency: str = "NGN"

    def __post_init__(self) -> None:
        if not isinstance(self.amount_minor, int) or isinstance(self.amount_minor, bool):
            raise TypeError("amount_minor must be an int (kobo), never a float")


@dataclass(frozen=True)
class KycSession:
    """Returned when we start a verification: where to send the user next."""

    provider: str
    provider_session_id: str
    hosted_url: str  # the provider's page where the user does BVN/NIN + liveness
    status: KycCheckStatus


@dataclass(frozen=True)
class KycResult:
    provider: str
    provider_session_id: str
    status: KycCheckStatus
    reason: str | None = None  # safe, non-PII explanation (e.g. "liveness failed")


@dataclass(frozen=True)
class Bank:
    code: str
    name: str


@dataclass(frozen=True)
class ResolvedAccount:
    account_name: str
    account_number: str
    bank_code: str


@dataclass(frozen=True)
class CollectionAccount:
    """The user's dedicated salary account (FR-07)."""

    provider: str
    provider_account_id: str
    account_number: str
    account_name: str
    bank_name: str


@dataclass(frozen=True)
class TransferRequest:
    # Our own unique reference. Sending the same reference twice must never pay twice.
    reference: str
    recipient_code: str
    amount: Money
    reason: str


@dataclass(frozen=True)
class TransferResult:
    reference: str
    provider_reference: str | None
    status: TransferStatus
    failure_reason: str | None = None


class WebhookEventType(StrEnum):
    PAYIN_CONFIRMED = "payin.confirmed"
    TRANSFER_UPDATED = "transfer.updated"
    KYC_UPDATED = "kyc.updated"
    IGNORED = "ignored"  # valid signature, but an event we don't act on


@dataclass(frozen=True)
class WebhookEvent:
    """A verified, normalized webhook. Adapters raise InvalidWebhookSignature instead of returning one."""

    provider: str
    type: WebhookEventType
    # The provider's unique id for this event/transaction: used to drop duplicates.
    dedupe_key: str
    occurred_at: datetime | None
    data: dict[str, Any] = field(default_factory=dict)


class ProviderError(Exception):
    """The provider could not be reached or returned an unexpected error."""


class InvalidWebhookSignature(Exception):
    """The webhook's signature did not match: it may be forged, so it is rejected."""


class WebhookNotConfigured(Exception):
    """We are missing the secret needed to check this provider's signature.

    Answered with 503 (not 401) so the provider retries after we fix our config,
    instead of dropping a possibly real event.
    """
