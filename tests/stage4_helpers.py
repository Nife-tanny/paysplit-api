"""Shared fakes for the beneficiary / split rule tests. No network, no real accounts.

- FakeResolver answers account lookups from a dict and counts provider calls, so
  tests can prove "each account is looked up once" (the cache) and simulate outages.
- FakePayments serves the bank list (or fails like an outage), salary accounts and pay-ins
  (stage 5), and transfers (stage 7): it keeps its own "provider side" record of transfers by
  reference, refuses a duplicate reference like Flutterwave does, and can fake timeouts.
"""

import threading
from collections.abc import Callable, Mapping

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import update
from sqlalchemy.orm import Session

from app.models import User
from app.providers.account_lookup import AccountLookupUnavailable, AccountNameResolver, AccountNotFound
from app.providers.flutterwave import FlutterwavePaymentProvider
from app.providers.payments import PaymentProvider
from app.providers.registry import (
    get_account_name_resolver,
    get_payment_router,
    get_webhook_lookup,
    get_webhook_provider,
)
from app.providers.router import RegionRouter
from app.providers.types import (
    Bank,
    CollectionAccount,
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
)
from app.services.banks import bank_directory
from tests.helpers import signed_in_user

DEMO_BANK, DEMO_ACCOUNT, DEMO_NAME = "044", "0690000031", "Forrest Green"
FLW_HASH = "flw_fake_secret_hash_for_tests"


class FakeResolver(AccountNameResolver):
    name = "fake-flutterwave"

    def __init__(self) -> None:
        self.names: dict[tuple[str, str], str] = {(DEMO_BANK, DEMO_ACCOUNT): DEMO_NAME}
        self.down = False  # True = every lookup is "unavailable" (both providers down)
        self.calls: list[tuple[str, str]] = []
        self._lock = threading.Lock()

    async def resolve(self, account_number: str, bank_code: str) -> ResolvedAccount:
        with self._lock:
            self.calls.append((bank_code, account_number))
        if self.down:
            raise AccountLookupUnavailable("fake outage")
        name = self.names.get((bank_code, account_number))
        if name is None:
            raise AccountNotFound("fake: no such account")
        return ResolvedAccount(
            account_name=name, account_number=account_number, bank_code=bank_code, provider=self.name
        )


class FakePayments(PaymentProvider):
    """Behaves like Flutterwave test mode where it matters (no network):
    - create_collection_account returns an account (or fails like an outage);
    - create_payin_charge "completes" the payment immediately (Flutterwave takes ~20 s);
    - verify_payin / find_payin answer from what was created, like the verify API.
    """

    name = "flutterwave"  # same name as the real adapter, so stored rows look real

    def __init__(self) -> None:
        self.banks = [Bank("044", "Access Bank"), Bank("058", "GTBank Plc"), Bank("057", "Zenith Bank")]
        self.fail = False  # bank list outage
        self.list_calls = 0
        self.account_fail = False
        self.account_calls: list[dict] = []
        self.payins: dict[str, PayinResult] = {}  # by provider transaction id
        self.charge_fail = False
        self.test_mode = True
        self.verify_fail = False
        self.charge_status = PayinStatus.SUCCESS
        self.fee_kobo = 2101  # Flutterwave test mode charged ₦21.01 on a ₦1,500.50 pay-in
        self._next_id = 9_000_000
        self._lock = threading.Lock()
        # --- Transfers (stage 7) ---
        # What a new transfer does: "pending" (queued, like Flutterwave), "success", "failed",
        # "not_sent" (proxy missing: nothing reaches the provider), "timeout_created" (the provider
        # created it but we got no answer), "timeout_lost" (no answer and nothing was created).
        self.transfer_mode = "pending"
        self.not_sent_code = "proxy_not_configured"
        self.transfer_fee_kobo = 1075  # ₦10.75, Flutterwave's NGN transfer fee band
        self.transfers: dict[str, TransferResult] = {}  # the provider's own record, by reference
        self.transfer_calls: list[TransferRequest] = []
        self.verify_transfer_calls: list[str] = []
        self.verify_transfer_fail = False

    # --- Transfers ---------------------------------------------------------------------------

    def set_transfer(self, reference: str, status: TransferStatus, reason: str | None = None) -> None:
        """The provider decides a transfer (what Flutterwave does ~1 minute later in test mode)."""
        with self._lock:
            old = self.transfers[reference]
            self.transfers[reference] = TransferResult(
                reference=reference,
                status=status,
                provider_status={"success": "SUCCESSFUL", "failed": "FAILED", "pending": "PENDING"}[status.value],
                provider_transfer_id=old.provider_transfer_id,
                fee_kobo=self.transfer_fee_kobo,
                failure_reason=reason,
            )

    async def transfer(self, request: TransferRequest) -> TransferResult:
        with self._lock:
            self.transfer_calls.append(request)
            mode = self.transfer_mode
            if mode == "not_sent":
                raise TransferNotSent(self.not_sent_code, "fake: nothing was sent")
            if request.reference in self.transfers:
                raise ProviderError("Flutterwave already has this reference; its status must be checked")
            if mode == "timeout_lost":
                raise ProviderError("fake timeout, nothing created")
            self._next_id += 1
            status = {"success": TransferStatus.SUCCESS, "failed": TransferStatus.FAILED}.get(
                mode, TransferStatus.PENDING
            )
            result = TransferResult(
                reference=request.reference,
                status=status,
                provider_status={"success": "SUCCESSFUL", "failed": "FAILED"}.get(mode, "NEW"),
                provider_transfer_id=str(self._next_id),
                fee_kobo=self.transfer_fee_kobo,
                failure_reason="DISBURSE FAILED: fake" if status is TransferStatus.FAILED else None,
            )
            self.transfers[request.reference] = result
        if mode == "timeout_created":
            raise ProviderError("fake timeout after the transfer was created")
        return result

    async def verify_transfer(self, reference: str) -> TransferResult | None:
        with self._lock:
            self.verify_transfer_calls.append(reference)
        if self.verify_transfer_fail:
            raise ProviderError("fake outage")
        return self.transfers.get(reference)

    @property
    def is_test_mode(self) -> bool:
        return self.test_mode

    async def list_banks(self) -> list[Bank]:
        self.list_calls += 1
        if self.fail:
            raise ProviderError("fake outage")
        return self.banks

    async def create_collection_account(self, reference: str, **kwargs: object) -> CollectionAccount:
        identity = kwargs["identity"]
        assert isinstance(identity, VerifiedIdentity)
        with self._lock:
            self.account_calls.append({"reference": reference, "id_type": identity.id_type, "number": identity.number})
        if self.account_fail:
            raise ProviderError("fake outage")
        return CollectionAccount(
            provider=self.name,
            provider_account_id=f"URF_{reference}",
            account_number="0067100155",
            account_name=f"{kwargs['first_name']} {kwargs['last_name']}",
            bank_name="Mock Bank",
            reference=reference,
        )

    def add_payin(
        self, reference: str, amount_kobo: int, status: PayinStatus = PayinStatus.SUCCESS, currency: str = "NGN"
    ) -> str:
        """Pretend money arrived at the provider for `reference`. Returns the provider transaction id."""
        with self._lock:
            self._next_id += 1
            transaction_id = str(self._next_id)
        self.payins[transaction_id] = PayinResult(
            provider=self.name,
            provider_transaction_id=transaction_id,
            reference=reference,
            amount=Money(amount_kobo, currency),
            fee_kobo=self.fee_kobo,
            status=status,
            provider_status={"success": "successful", "failed": "failed", "pending": "pending"}[status.value],
        )
        return transaction_id

    async def verify_payin(self, provider_transaction_id: str) -> PayinResult:
        if self.verify_fail:
            raise ProviderError("fake outage")
        if provider_transaction_id not in self.payins:
            raise PayinNotFound("no such transaction")  # like Flutterwave's "No transaction was found"
        return self.payins[provider_transaction_id]

    async def find_payin(self, reference: str) -> PayinResult | None:
        if self.verify_fail:
            raise ProviderError("fake outage")
        return next((p for p in self.payins.values() if p.reference == reference), None)

    async def create_payin_charge(self, reference: str, amount: Money, email: str) -> str:
        if self.charge_fail:
            raise ProviderError("fake outage")
        self.add_payin(reference, amount.amount_minor, self.charge_status)
        return f"MockFLWRef-{reference}"

    def handle_webhook(self, headers: Mapping[str, str], raw_body: bytes) -> WebhookEvent:
        # The REAL Flutterwave signature check and parsing; only the network calls are faked.
        return FlutterwavePaymentProvider(None, webhook_hash=SecretStr(FLW_HASH)).handle_webhook(headers, raw_body)


class Providers:
    def __init__(self) -> None:
        self.resolver = FakeResolver()
        self.payments = FakePayments()


@pytest.fixture
def providers(client: TestClient) -> Providers:
    fakes = Providers()
    router = RegionRouter(verification={}, payments={"NG": lambda: fakes.payments})

    def webhook_lookup(name: str):  # noqa: ANN202
        return fakes.payments if name == "flutterwave" else get_webhook_provider(name)

    overrides: dict[Callable, Callable] = {
        get_account_name_resolver: lambda: fakes.resolver,
        get_payment_router: lambda: router,
        get_webhook_lookup: lambda: webhook_lookup,
    }
    client.app.dependency_overrides.update(overrides)  # type: ignore[attr-defined]
    bank_directory.clear()  # the bank list cache must not leak between tests
    return fakes


def user(api: TestClient, outbox, email: str = "ada@example.com") -> dict[str, str]:  # noqa: ANN001
    """A signed-in user (email verified, NO KYC yet). Returns the Authorization header."""
    return signed_in_user(api, outbox, email)


def approve_kyc(db: Session, email: str = "ada@example.com", status: str = "approved") -> None:
    """Set the user's profile + KYC status the way the KYC service would (stage 3 is tested separately)."""
    db.execute(
        update(User).where(User.email == email).values(kyc_status=status, country="NG", phone_e164="+2348031234567")
    )
    db.commit()


def add_beneficiary(api: TestClient, headers: dict[str, str], **overrides: str) -> dict:
    body = {"name": "Mum", "category": "family", "bank_code": DEMO_BANK, "account_number": DEMO_ACCOUNT}
    body.update(overrides)
    response = api.post("/v1/beneficiaries", json=body, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def add_wallet(api: TestClient, headers: dict[str, str], name: str = "Rent") -> dict:
    response = api.post("/v1/wallets", json={"name": name, "category": "rent"}, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def rule_body(destination: dict, destination_type: str = "wallet", **overrides: object) -> dict:
    body: dict[str, object] = {
        "name": f"To {destination['name']}",
        "destination_type": destination_type,
        "destination_id": destination["id"],
        "allocation_type": "percentage",
        "percentage_bps": 2500,
        "priority": 1,
    }
    body.update(overrides)
    return body


def add_rule(api: TestClient, headers: dict[str, str], destination: dict, **overrides: object) -> dict:
    response = api.post("/v1/split-rules", json=rule_body(destination, **overrides), headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def activate(api: TestClient, headers: dict[str, str], rule_id: str):  # noqa: ANN201
    return api.post(f"/v1/split-rules/{rule_id}/activate", json={"confirm": True}, headers=headers)
