"""Flutterwave transfer adapter (stage 7): the Fixie proxy rule, request shape and answer mapping.

No network: httpx.MockTransport plays Flutterwave, and a recording stand-in for httpx.AsyncClient
shows which calls are built with the proxy.
"""

import json
from typing import Any

import anyio
import httpx
import pytest
from pydantic import SecretStr

from app.core.config import Settings
from app.providers import flutterwave as flw
from app.providers.flutterwave import FlutterwavePaymentProvider, json_with_amount, strip_mock_suffix
from app.providers.types import Money, ProviderError, TransferNotSent, TransferRequest, TransferStatus

TEST_KEY = SecretStr("FLWSECK_TEST-abc123-X")
LIVE_KEY = SecretStr("FLWSECK-live123-X")
PROXY = SecretStr("http://fixie:s3cr3t-pass@velodrome.usefixie.com:80")
REQUEST = TransferRequest(
    reference="psout_0123abcd",
    bank_code="044",
    account_number="0690000031",
    account_name="Forrest Green",
    amount=Money(6_250_050),  # ₦62,500.50
    narration="PaySplit transfer: Mum",
)


def adapter(handler: Any = None, *, key: SecretStr = TEST_KEY, proxy: SecretStr | None = PROXY, mock: str = "success"):  # noqa: ANN201
    transport = httpx.MockTransport(handler) if handler else None
    return FlutterwavePaymentProvider(key, transport=transport, transfer_proxy_url=proxy, test_transfer_mock=mock)


def ok_transfer(status: str = "NEW", **extra: Any) -> dict:
    return {
        "status": "success",
        "message": "Transfer Queued Successfully",
        "data": {"id": 41, "status": status, **extra},
    }


# --- The proxy rule (Nife's decision) ---------------------------------------------------------


def test_missing_fixie_url_refuses_transfers_without_any_call() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=ok_transfer())

    provider = adapter(handler, proxy=None)
    with pytest.raises(TransferNotSent) as error:
        anyio.run(provider.transfer, REQUEST)
    assert error.value.code == "proxy_not_configured"
    assert "FIXIE_URL" in str(error.value)
    with pytest.raises(TransferNotSent):
        anyio.run(provider.verify_transfer, REQUEST.reference)
    assert calls == []  # never went direct
    assert provider.transfer_setup()["transfer_route"] == "refused_no_proxy"


class RecordingClient:
    """Stands in for httpx.AsyncClient: remembers how each client was built."""

    built: list[dict] = []

    def __init__(self, **kwargs: Any) -> None:
        RecordingClient.built.append(kwargs)

    async def __aenter__(self) -> "RecordingClient":
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        if path == "/transfers" and method == "GET":
            return httpx.Response(200, json={"status": "success", "data": []})
        if path == "/transfers":
            return httpx.Response(200, json=ok_transfer())
        return httpx.Response(200, json={"status": "success", "data": [{"code": "044", "name": "Access Bank"}]})

    async def get(self, path: str, **kwargs: Any) -> httpx.Response:
        return await self.request("GET", path, **kwargs)


def test_only_transfer_calls_use_the_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    RecordingClient.built = []
    monkeypatch.setattr(flw.httpx, "AsyncClient", RecordingClient)
    provider = adapter()

    anyio.run(provider.transfer, REQUEST)
    anyio.run(provider.verify_transfer, REQUEST.reference)
    anyio.run(provider.list_banks)
    transfer_create, transfer_status, banks = RecordingClient.built
    for options in (transfer_create, transfer_status):
        assert options["proxy"] == PROXY.get_secret_value()
        assert options["trust_env"] is False  # ignores machine-wide proxy variables
    assert "proxy" not in banks  # everything else goes direct (saves the 500 requests/month)


def test_proxy_connection_failure_is_not_sent_and_hides_the_proxy_url() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ProxyError(f"407 from {PROXY.get_secret_value()}")

    with pytest.raises(TransferNotSent) as error:
        anyio.run(adapter(handler).transfer, REQUEST)
    assert error.value.code == "proxy_or_network_unreachable"
    assert "s3cr3t" not in str(error.value)
    assert error.value.__cause__ is None and error.value.__suppress_context__  # original message dropped


def test_settings_never_print_the_proxy_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FIXIE_URL", PROXY.get_secret_value())
    settings = Settings()
    assert "s3cr3t" not in repr(settings)
    assert settings.fixie_url is not None and settings.fixie_url.get_secret_value() == PROXY.get_secret_value()
    monkeypatch.setenv("FIXIE_URL", "")
    assert Settings().fixie_url is None  # blank = not set = transfers refused


# --- Request shape and answers ------------------------------------------------------------------


def test_transfer_request_shape_and_test_mode_mock_suffix() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=ok_transfer(fee=10.75))

    result = anyio.run(adapter(handler).transfer, REQUEST)
    body = json.loads(seen[0].content)
    assert seen[0].url.path == "/v3/transfers"
    assert b'"amount": 62500.50' in seen[0].content  # exact decimal number, never a float
    assert body["reference"] == "psout_0123abcd_PMCKDU_1"  # test mode: succeed after 1 minute
    assert (body["account_bank"], body["account_number"], body["currency"]) == ("044", "0690000031", "NGN")
    assert (result.reference, result.status, result.provider_transfer_id) == (
        "psout_0123abcd",
        TransferStatus.PENDING,
        "41",
    )
    assert result.fee_kobo == 1075


@pytest.mark.parametrize(
    ("key", "mock", "suffix"),
    [(TEST_KEY, "failure", "_PMCK_ST_FDU_1"), (TEST_KEY, "none", ""), (LIVE_KEY, "success", "")],
)
def test_mock_suffix_only_in_test_mode(key: SecretStr, mock: str, suffix: str) -> None:
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=ok_transfer())

    anyio.run(adapter(handler, key=key, mock=mock).transfer, REQUEST)
    assert seen[0]["reference"] == REQUEST.reference + suffix


@pytest.mark.parametrize(
    ("status", "body", "expected", "code"),
    [
        (
            400,
            {"status": "error", "message": "Please enable IP Whitelisting to access this service"},
            TransferNotSent,
            "ip_not_whitelisted",
        ),
        (400, {"status": "error", "message": "Invalid account number"}, TransferNotSent, "rejected_by_provider"),
        (400, {"status": "error", "message": "Duplicate transfer reference"}, ProviderError, None),
        (500, {"status": "error", "message": "Internal error"}, ProviderError, None),
        (429, {"status": "error", "message": "Too many requests"}, ProviderError, None),
    ],
)
def test_transfer_refusals_are_classified(status: int, body: dict, expected: type, code: str | None) -> None:
    provider = adapter(lambda request: httpx.Response(status, json=body))
    with pytest.raises(expected) as error:
        anyio.run(provider.transfer, REQUEST)
    if code is None:
        assert not isinstance(error.value, TransferNotSent)  # unknown outcome: check before retrying
    else:
        assert error.value.code == code


def test_a_read_timeout_is_uncertain_not_failed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("no answer")

    with pytest.raises(ProviderError) as error:
        anyio.run(adapter(handler).transfer, REQUEST)
    assert not isinstance(error.value, TransferNotSent)


def test_verify_transfer_finds_our_reference_and_maps_statuses() -> None:
    wire = "psout_0123abcd_PMCKDU_1"

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["reference"] == wire
        item = {"id": 41, "reference": wire, "status": "FAILED", "fee": 10.75, "complete_message": "DISBURSE FAILED"}
        return httpx.Response(200, json={"status": "success", "data": [item]})

    result = anyio.run(adapter(handler).verify_transfer, "psout_0123abcd")
    assert result is not None
    assert (result.reference, result.status, result.failure_reason) == (
        "psout_0123abcd",
        TransferStatus.FAILED,
        "DISBURSE FAILED",
    )
    empty = adapter(lambda request: httpx.Response(200, json={"status": "success", "data": []}))
    assert anyio.run(empty.verify_transfer, "psout_0123abcd") is None  # Flutterwave has no such transfer


def test_transfer_webhook_reference_loses_the_mock_suffix() -> None:
    provider = FlutterwavePaymentProvider(TEST_KEY, webhook_hash=SecretStr("h"))
    raw = json.dumps(
        {"event": "transfer.completed", "data": {"id": 7, "reference": "psout_ab_r2_PMCK_ST_FDU_1", "status": "FAILED"}}
    ).encode()
    event = provider.handle_webhook({"verif-hash": "h"}, raw)
    assert event.data["reference"] == "psout_ab_r2"
    assert event.dedupe_key == "transfer.completed:7:failed"
    assert strip_mock_suffix("psout_ab_PMCK") == "psout_ab"
    assert strip_mock_suffix("psout_ab") == "psout_ab"


def test_json_with_amount_is_exact() -> None:
    body = json_with_amount({"a": 1}, "62500.50")
    assert body == b'{"a": 1, "amount": 62500.50}'
    assert json.loads(body)["a"] == 1
    with pytest.raises(ValueError):
        json_with_amount({"a": 1}, "1e5")
