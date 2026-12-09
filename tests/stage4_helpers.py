"""Shared fakes for the beneficiary / split rule tests. No network, no real accounts.

- FakeResolver answers account lookups from a dict and counts provider calls, so
  tests can prove "each account is looked up once" (the cache) and simulate outages.
- FakePayments serves the bank list (or fails like an outage).
"""

import threading
from collections.abc import Callable, Mapping

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update
from sqlalchemy.orm import Session

from app.models import User
from app.providers.account_lookup import AccountLookupUnavailable, AccountNameResolver, AccountNotFound
from app.providers.payments import PaymentProvider
from app.providers.registry import get_account_name_resolver, get_payment_router
from app.providers.router import RegionRouter
from app.providers.types import Bank, ProviderError, ResolvedAccount, WebhookEvent
from app.services.banks import bank_directory
from tests.helpers import signed_in_user

DEMO_BANK, DEMO_ACCOUNT, DEMO_NAME = "044", "0690000031", "Forrest Green"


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
    name = "fake-payments"

    def __init__(self) -> None:
        self.banks = [Bank("044", "Access Bank"), Bank("058", "GTBank Plc"), Bank("057", "Zenith Bank")]
        self.fail = False
        self.list_calls = 0

    async def list_banks(self) -> list[Bank]:
        self.list_calls += 1
        if self.fail:
            raise ProviderError("fake outage")
        return self.banks

    async def create_collection_account(self, *args: object, **kwargs: object):  # noqa: ANN201
        raise NotImplementedError

    async def create_recipient(self, *args: object):  # noqa: ANN201
        raise NotImplementedError

    async def transfer(self, *args: object):  # noqa: ANN201
        raise NotImplementedError

    async def verify_transfer(self, *args: object):  # noqa: ANN201
        raise NotImplementedError

    def handle_webhook(self, headers: Mapping[str, str], raw_body: bytes) -> WebhookEvent:
        raise NotImplementedError


class Providers:
    def __init__(self) -> None:
        self.resolver = FakeResolver()
        self.payments = FakePayments()


@pytest.fixture
def providers(client: TestClient) -> Providers:
    fakes = Providers()
    router = RegionRouter(verification={}, payments={"NG": lambda: fakes.payments})
    overrides: dict[Callable, Callable] = {
        get_account_name_resolver: lambda: fakes.resolver,
        get_payment_router: lambda: router,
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
