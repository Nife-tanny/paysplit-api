"""Account-name lookup adapters (FR-12).

These tests use a fake HTTP transport that replays the provider's documented
response shapes, so no real provider is called. The real sandboxes are checked
by scripts/sandbox_check.py instead.
"""

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import Settings
from app.providers import registry
from app.providers.account_lookup import AccountLookupUnavailable, AccountNotFound
from app.providers.flutterwave import FlutterwaveAccountNameResolver
from app.providers.paystack import PaystackAccountNameResolver

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def fake_transport(status: int, body: dict | str, seen: list[httpx.Request] | None = None) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        if isinstance(body, str):
            return httpx.Response(status, text=body, headers={"content-type": "text/html"})
        return httpx.Response(status, json=body)

    return httpx.MockTransport(handler)


def paystack(status: int, body: dict | str, seen: list | None = None) -> PaystackAccountNameResolver:
    return PaystackAccountNameResolver(SecretStr("sk_test_fake"), transport=fake_transport(status, body, seen))


def flutterwave(status: int, body: dict | str, seen: list | None = None) -> FlutterwaveAccountNameResolver:
    return FlutterwaveAccountNameResolver(SecretStr("FLWSECK_TEST-fake"), transport=fake_transport(status, body, seen))


# --- Paystack ---


async def test_paystack_returns_account_name() -> None:
    seen: list[httpx.Request] = []
    resolver = paystack(200, {"status": True, "data": {"account_name": "FORREST GREEN"}}, seen)
    result = await resolver.resolve("0690000031", "044")
    assert result.account_name == "FORREST GREEN"
    assert seen[0].url.params["bank_code"] == "044"
    assert seen[0].headers["Authorization"] == "Bearer sk_test_fake"


async def test_paystack_unresolvable_account_is_not_found() -> None:
    with pytest.raises(AccountNotFound):
        await paystack(422, {"status": False, "message": "Could not resolve account name."}).resolve("1", "044")


async def test_paystack_daily_test_limit_is_unavailable_not_invalid() -> None:
    # The user's account is probably fine: we must not tell them it's wrong.
    body = {"status": False, "message": "Test mode daily limit of 3 live bank resolves exceeded."}
    with pytest.raises(AccountLookupUnavailable):
        await paystack(429, body).resolve("0690000031", "044")


async def test_paystack_gateway_error_page_is_unavailable() -> None:
    with pytest.raises(AccountLookupUnavailable):
        await paystack(504, "<html>Gateway Timeout</html>").resolve("0690000031", "044")


async def test_paystack_without_key_is_unavailable() -> None:
    with pytest.raises(AccountLookupUnavailable):
        await PaystackAccountNameResolver(None).resolve("0690000031", "044")


# --- Flutterwave ---


async def test_flutterwave_returns_account_name() -> None:
    seen: list[httpx.Request] = []
    body = {"status": "success", "data": {"account_number": "0690000031", "account_name": "Forrest Green"}}
    result = await flutterwave(200, body, seen).resolve("0690000031", "044")
    assert result.account_name == "Forrest Green"
    assert seen[0].method == "POST"


async def test_flutterwave_503_is_unavailable() -> None:
    # Exactly what Flutterwave's test mode returned on Dec 9.
    body = {"status": "error", "message": "An error occurred. Please contact support", "data": None}
    with pytest.raises(AccountLookupUnavailable):
        await flutterwave(503, body).resolve("0690000031", "044")


async def test_flutterwave_400_is_not_found() -> None:
    with pytest.raises(AccountNotFound):
        await flutterwave(
            400, {"status": "error", "message": "Sorry, recipient account could not be validated"}
        ).resolve("1", "044")


async def test_network_failure_is_unavailable() -> None:
    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    resolver = FlutterwaveAccountNameResolver(SecretStr("FLWSECK_TEST-fake"), transport=httpx.MockTransport(broken))
    with pytest.raises(AccountLookupUnavailable):
        await resolver.resolve("0690000031", "044")


# --- Wiring: one setting switches the provider ---


@pytest.mark.parametrize(
    ("setting", "expected"),
    [("paystack", PaystackAccountNameResolver), ("flutterwave", FlutterwaveAccountNameResolver)],
)
def test_setting_selects_lookup_provider(monkeypatch: pytest.MonkeyPatch, setting: str, expected: type) -> None:
    settings = Settings(environment="test", account_lookup_provider=setting)
    monkeypatch.setattr(registry, "get_settings", lambda: settings)
    assert isinstance(registry.get_account_name_resolver(), expected)


def test_default_lookup_provider_is_paystack() -> None:
    assert Settings(environment="test").account_lookup_provider == "paystack"
