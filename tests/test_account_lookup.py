"""Account-name lookup adapters (FR-12).

These tests use a fake HTTP transport that replays the provider's documented
response shapes, so no real provider is called. The real sandboxes are checked
by scripts/sandbox_check.py instead.
"""

import json

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import Settings
from app.providers import registry
from app.providers.account_lookup import (
    AccountLookupUnavailable,
    AccountNameResolver,
    AccountNotFound,
    FallbackAccountNameResolver,
)
from app.providers.flutterwave import FlutterwaveAccountNameResolver, FlutterwavePaymentProvider
from app.providers.paystack import PaystackAccountNameResolver
from app.providers.types import ProviderError, ResolvedAccount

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


# --- Wiring: Flutterwave first, Paystack as fallback (stage 4, Nife's decision) ---


def _chain_for(monkeypatch: pytest.MonkeyPatch, **overrides: str) -> list[type]:
    settings = Settings(environment="test", **overrides)
    monkeypatch.setattr(registry, "get_settings", lambda: settings)
    resolver = registry.get_account_name_resolver()
    assert isinstance(resolver, FallbackAccountNameResolver)
    return [type(r) for r in resolver.resolvers]


def test_default_chain_is_flutterwave_then_paystack(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _chain_for(monkeypatch) == [FlutterwaveAccountNameResolver, PaystackAccountNameResolver]


def test_settings_can_swap_or_drop_the_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _chain_for(monkeypatch, account_lookup_provider="paystack", account_lookup_fallback="flutterwave") == [
        PaystackAccountNameResolver,
        FlutterwaveAccountNameResolver,
    ]
    assert _chain_for(monkeypatch, account_lookup_fallback="none") == [FlutterwaveAccountNameResolver]
    # The same provider is never asked twice.
    assert _chain_for(monkeypatch, account_lookup_provider="paystack") == [PaystackAccountNameResolver]


# --- The fallback chain itself ---


class Scripted(AccountNameResolver):
    """Answers with a name, or raises the given exception. Counts calls."""

    def __init__(self, name: str, outcome: str | Exception) -> None:
        self.name = name
        self.outcome = outcome
        self.calls = 0

    async def resolve(self, account_number: str, bank_code: str) -> ResolvedAccount:
        self.calls += 1
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return ResolvedAccount(account_name=self.outcome, account_number=account_number, bank_code=bank_code)


async def test_first_answer_wins_and_the_fallback_is_not_called() -> None:
    first, second = Scripted("flutterwave", "FORREST GREEN"), Scripted("paystack", "OTHER")
    resolved = await FallbackAccountNameResolver([first, second]).resolve("0690000031", "044")
    assert (resolved.account_name, resolved.provider) == ("FORREST GREEN", "flutterwave")
    assert second.calls == 0


async def test_fallback_answers_when_the_first_is_down() -> None:
    first = Scripted("flutterwave", AccountLookupUnavailable("503"))
    resolved = await FallbackAccountNameResolver([first, Scripted("paystack", "ADA OBI")]).resolve("0123456789", "058")
    assert (resolved.account_name, resolved.provider) == ("ADA OBI", "paystack")


async def test_not_found_by_one_and_unavailable_other_is_not_found() -> None:
    chain = FallbackAccountNameResolver(
        [Scripted("flutterwave", AccountNotFound("invalid")), Scripted("paystack", AccountLookupUnavailable("429"))]
    )
    with pytest.raises(AccountNotFound):
        await chain.resolve("1234567890", "044")


async def test_not_found_by_both_is_not_found() -> None:
    chain = FallbackAccountNameResolver(
        [Scripted("flutterwave", AccountNotFound("invalid")), Scripted("paystack", AccountNotFound("invalid"))]
    )
    with pytest.raises(AccountNotFound):
        await chain.resolve("1234567890", "044")


async def test_primary_down_and_fallback_not_found_is_unverified_not_blocked() -> None:
    """Nife's stage 4 rule: if the lookups fail, save as "name unverified". Only the primary's
    "not found" is final (Paystack test mode answers "not found" for most real accounts)."""
    chain = FallbackAccountNameResolver(
        [Scripted("flutterwave", AccountLookupUnavailable("503")), Scripted("paystack", AccountNotFound("invalid"))]
    )
    with pytest.raises(AccountLookupUnavailable):
        await chain.resolve("1234567890", "044")


async def test_a_single_resolver_not_found_is_not_found() -> None:
    with pytest.raises(AccountNotFound):
        await FallbackAccountNameResolver([Scripted("flutterwave", AccountNotFound("x"))]).resolve("1234567890", "044")


async def test_not_found_by_the_first_still_asks_the_fallback() -> None:
    """Flutterwave test mode only knows its own test accounts, so Paystack gets a say."""
    second = Scripted("paystack", "REAL PERSON")
    resolved = await FallbackAccountNameResolver([Scripted("flutterwave", AccountNotFound("x")), second]).resolve(
        "0123456789", "058"
    )
    assert resolved.account_name == "REAL PERSON" and second.calls == 1


async def test_everyone_unavailable_is_unavailable() -> None:
    chain = FallbackAccountNameResolver(
        [Scripted("flutterwave", AccountLookupUnavailable("a")), Scripted("paystack", AccountLookupUnavailable("b"))]
    )
    with pytest.raises(AccountLookupUnavailable):
        await chain.resolve("0690000031", "044")


# --- Flutterwave bank list (GET /banks/NG) ---


async def test_flutterwave_bank_list_dedupes_and_sorts() -> None:
    body = {
        "status": "success",
        "data": [
            {"id": 1, "code": "057", "name": "Zenith Bank"},
            {"id": 2, "code": "044", "name": "Access Bank"},
            {"id": 3, "code": "044", "name": "Access Bank (Diamond)"},
            {"id": 4, "code": "", "name": "Broken row"},
        ],
    }
    provider = FlutterwavePaymentProvider(SecretStr("FLWSECK_TEST-fake"), transport=fake_transport(200, body))
    banks = await provider.list_banks()
    assert [(b.code, b.name) for b in banks] == [("044", "Access Bank"), ("057", "Zenith Bank")]


async def test_flutterwave_bank_list_error_is_provider_error() -> None:
    provider = FlutterwavePaymentProvider(SecretStr("FLWSECK_TEST-fake"), transport=fake_transport(503, {}))
    with pytest.raises(ProviderError):
        await provider.list_banks()
    with pytest.raises(ProviderError):
        await FlutterwavePaymentProvider(None).list_banks()  # no key configured


# --- Flutterwave salary account, pay-in verify and webhook (stage 5) ---

from app.providers.flutterwave import kobo_to_naira, naira_to_kobo  # noqa: E402
from app.providers.types import (  # noqa: E402
    IdentifierType,
    InvalidWebhookSignature,
    PayinStatus,
    VerifiedIdentity,
    WebhookEventType,
    WebhookNotConfigured,
)


@pytest.mark.parametrize(("naira", "kobo"), [(1500.5, 150050), (21.01, 2101), (0.1, 10), ("250000", 25_000_000)])
def test_naira_to_kobo_is_exact(naira: object, kobo: int) -> None:
    assert naira_to_kobo(naira) == kobo


@pytest.mark.parametrize("bad", [10.001, "abc", -5, None])
def test_naira_to_kobo_refuses_fractions_of_kobo_and_junk(bad: object) -> None:
    with pytest.raises(ProviderError):
        naira_to_kobo(bad)


def test_kobo_to_naira_string() -> None:
    assert (kobo_to_naira(5_000_050), kobo_to_naira(7), kobo_to_naira(100)) == ("50000.50", "0.07", "1.00")


async def test_static_account_sends_nin_as_nin() -> None:
    seen: list[httpx.Request] = []
    body = {
        "status": "success",
        "data": {"account_number": "0067100155", "bank_name": "Mock Bank", "order_ref": "URF_1"},
    }
    provider = FlutterwavePaymentProvider(SecretStr("FLWSECK_TEST-x"), transport=fake_transport(200, body, seen))
    account = await provider.create_collection_account(
        "psva_abc_1",
        first_name="Ada",
        last_name="Obi",
        email="ada@example.com",
        phone="+2348031234567",
        identity=VerifiedIdentity(IdentifierType.NIN, "12345678901"),
    )
    sent = json.loads(seen[0].content)
    assert sent["nin"] == "12345678901" and "bvn" not in sent and sent["is_permanent"] is True
    assert sent["tx_ref"] == "psva_abc_1"
    assert (account.account_number, account.bank_name, account.provider_account_id) == (
        "0067100155",
        "Mock Bank",
        "URF_1",
    )
    assert "12345678901" not in repr(VerifiedIdentity(IdentifierType.NIN, "12345678901"))  # never in tracebacks


async def test_static_account_failure_does_not_leak_the_number() -> None:
    provider = FlutterwavePaymentProvider(SecretStr("FLWSECK_TEST-x"), transport=fake_transport(400, {"message": "x"}))
    with pytest.raises(ProviderError) as caught:
        await provider.create_collection_account(
            "r",
            first_name="A",
            last_name="B",
            email="e@example.com",
            phone="1",
            identity=VerifiedIdentity(IdentifierType.BVN, "22222222222"),
        )
    assert "22222222222" not in str(caught.value)


async def test_verify_payin_parses_amount_fee_and_status() -> None:
    body = {
        "status": "success",
        "data": {
            "id": 10663886,
            "tx_ref": "psadm_1",
            "amount": 1500.5,
            "currency": "NGN",
            "status": "successful",
            "app_fee": 21.01,
        },
    }
    provider = FlutterwavePaymentProvider(SecretStr("FLWSECK_TEST-x"), transport=fake_transport(200, body))
    result = await provider.verify_payin("10663886")
    assert (result.amount.amount_minor, result.fee_kobo, result.status, result.reference) == (
        150050,
        2101,
        PayinStatus.SUCCESS,
        "psadm_1",
    )
    with pytest.raises(ProviderError):
        await provider.verify_payin("../../etc")  # ids are numeric: nothing odd reaches the URL


async def test_find_payin_unknown_reference_is_none() -> None:
    body = {"status": "error", "message": "No transaction was found for this id", "data": None}
    provider = FlutterwavePaymentProvider(SecretStr("FLWSECK_TEST-x"), transport=fake_transport(400, body))
    assert await provider.find_payin("psadm_nope") is None


def test_flutterwave_webhook_hash_check() -> None:
    provider = FlutterwavePaymentProvider(None, webhook_hash=SecretStr("my-hash"))
    body = json.dumps({"event": "charge.completed", "data": {"id": 5, "tx_ref": "psva_1", "status": "successful"}})
    event = provider.handle_webhook({"verif-hash": "my-hash"}, body.encode())
    assert (event.type, event.data["transaction_id"], event.dedupe_key) == (
        WebhookEventType.PAYIN_CONFIRMED,
        "5",
        "charge.completed:5:successful",
    )
    for headers in ({}, {"verif-hash": "MY-HASH"}, {"verif-hash": "nope"}):
        with pytest.raises(InvalidWebhookSignature):
            provider.handle_webhook(headers, body.encode())
    with pytest.raises(WebhookNotConfigured):
        FlutterwavePaymentProvider(None).handle_webhook({"verif-hash": "x"}, body.encode())
