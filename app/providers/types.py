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
    from KycSessionState in app/services/kyc.py.
    """

    PENDING = "pending"
    IN_REVIEW = "in_review"
    APPROVED = "approved"
    REJECTED = "rejected"


class KycSessionState(StrEnum):
    """Where one verification session stands, in provider-neutral words.

    The Scope's four statuses (above) can't tell "the user walked away, start again"
    apart from "the user is still busy": both are just "pending". The PRD needs that
    difference (In progress vs Action required), so each adapter also reports one of
    these states. Every provider's wording maps onto this one list.
    """

    OPEN = "open"  # created or in progress: the user can continue on the hosted page
    NEEDS_USER_ACTION = "needs_user_action"  # the provider asks the user to resubmit something
    IN_REVIEW = "in_review"  # waiting for a manual review
    APPROVED = "approved"
    REJECTED = "rejected"  # declined for who the person is (e.g. liveness failed): not just a typo
    # Declined because the BVN/NIN lookup failed (number not found, details don't match, registry
    # down). Final for THIS session, but the user can fix it and retry with a new session.
    LOOKUP_FAILED = "lookup_failed"
    CLOSED = "closed"  # abandoned or expired before a decision: a new session is needed
    APPROVAL_EXPIRED = "approval_expired"  # was approved, but the approval has expired

    @property
    def check_status(self) -> KycCheckStatus:
        """The Scope's four-value status for this state."""
        if self is KycSessionState.APPROVED:
            return KycCheckStatus.APPROVED
        if self in (KycSessionState.REJECTED, KycSessionState.LOOKUP_FAILED):
            return KycCheckStatus.REJECTED
        if self is KycSessionState.IN_REVIEW:
            return KycCheckStatus.IN_REVIEW
        return KycCheckStatus.PENDING

    @property
    def is_decided(self) -> bool:
        """A final decision for this session (approved, rejected or lookup failed)."""
        return self in (KycSessionState.APPROVED, KycSessionState.REJECTED, KycSessionState.LOOKUP_FAILED)


class KycDeclineReason(StrEnum):
    """Why a session was declined, in provider-neutral words (no personal data)."""

    ID_NOT_FOUND = "id_not_found"  # no record for that BVN/NIN: probably a wrong number
    DETAILS_MISMATCH = "details_mismatch"  # record found, but name / date of birth don't match
    PROVIDER_UNAVAILABLE = "provider_unavailable"  # the registry couldn't be reached: not the user's fault
    LIVENESS_FAILED = "liveness_failed"  # the selfie check failed (possible spoof)
    FACE_MISMATCH = "face_mismatch"  # the selfie doesn't match the face on record
    OTHER = "other"  # declined for a reason the provider didn't detail (age, fraud signals...)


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
    state: KycSessionState
    provider_status: str  # the provider's own word, kept for support and debugging
    expires_at: datetime | None = None

    @property
    def status(self) -> KycCheckStatus:
        return self.state.check_status


@dataclass(frozen=True)
class KycResult:
    """The provider's current answer for one session (from get_status)."""

    provider: str
    provider_session_id: str
    state: KycSessionState
    provider_status: str
    user_reference: str | None = None  # the internal user id we sent when starting
    reason: KycDeclineReason | None = None  # only for declined sessions

    @property
    def status(self) -> KycCheckStatus:
        return self.state.check_status


@dataclass(frozen=True)
class Bank:
    code: str
    name: str


@dataclass(frozen=True)
class ResolvedAccount:
    account_name: str
    account_number: str
    bank_code: str
    provider: str | None = None  # which lookup provider answered (set by the fallback chain)


@dataclass(frozen=True)
class VerifiedIdentity:
    """The identity number a KYC provider verified (stage 5: needed to open the salary account).

    Held in memory for one request only: PaySplit never stores or logs `number`.
    `repr=False` keeps it out of tracebacks and debug prints.
    """

    id_type: IdentifierType
    number: str = field(repr=False)


@dataclass(frozen=True)
class CollectionAccount:
    """The user's dedicated salary account (FR-07)."""

    provider: str
    provider_account_id: str  # the provider's own reference for the account (Flutterwave: order_ref)
    account_number: str
    account_name: str
    bank_name: str
    reference: str  # OUR reference sent at creation; pay-ins into the account carry it back


class PayinStatus(StrEnum):
    PENDING = "pending"
    SUCCESS = "success"
    FAILED = "failed"


@dataclass(frozen=True)
class PayinResult:
    """The provider's authoritative answer about one incoming payment (from its verify API)."""

    provider: str
    provider_transaction_id: str  # unique per payment at the provider: our duplicate guard
    reference: str | None  # the tx_ref: a salary account reference or an admin pay-in reference
    amount: Money
    fee_kobo: int  # what the provider kept as its fee (0 if unknown)
    status: PayinStatus
    provider_status: str


@dataclass(frozen=True)
class TransferRequest:
    """One bank transfer instruction (stage 7).

    `reference` is ours and unique per instruction. Sending the same reference twice must never
    pay twice: providers refuse a reference they have already seen, which is exactly what makes a
    resend after a timeout safe.
    """

    reference: str
    bank_code: str
    account_number: str = field(repr=False)  # personal data: kept out of tracebacks and debug prints
    account_name: str = field(repr=False)
    amount: Money
    narration: str


@dataclass(frozen=True)
class TransferResult:
    """The provider's answer about one transfer (after creating it, or when asked for its status)."""

    reference: str  # OUR reference (adapters strip any provider-specific additions)
    status: TransferStatus  # PENDING (queued), SUCCESS or FAILED. Adapters never return RETRYING.
    provider_status: str  # the provider's own word (NEW, PENDING, SUCCESSFUL, FAILED...)
    provider_transfer_id: str | None = None
    fee_kobo: int | None = None  # what the provider charged PaySplit for the transfer, when it says
    failure_reason: str | None = None  # the provider's short explanation for a failure (no personal data)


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


class PayinNotFound(ProviderError):  # noqa: N818
    """The provider answered clearly that this transaction does not exist (not an outage).

    Retrying will never change that answer, so a webhook naming it is recorded as unmatched
    and answered 200 instead of 503.
    """


class TransferNotSent(ProviderError):  # noqa: N818
    """We are CERTAIN the provider did not create the transfer (nothing was sent, or it refused before
    creating anything). Safe to try again. Different from a plain ProviderError (e.g. a timeout after
    sending), where the transfer may or may not exist and must be checked before any retry.

    `code` is a short machine word shown in the payout's history, e.g. proxy_not_configured.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class InvalidWebhookSignature(Exception):
    """The webhook's signature did not match: it may be forged, so it is rejected."""


class MalformedWebhook(Exception):  # noqa: N818
    """The signature was VALID but the body can't be read (not JSON, wrong shape).

    It really came from the provider, so it is recorded and answered 200: asking the provider to
    send the same broken body again would never help.
    """


class WebhookNotConfigured(Exception):
    """We are missing the secret needed to check this provider's signature.

    Answered with 503 (not 401) so the provider retries after we fix our config,
    instead of dropping a possibly real event.
    """
