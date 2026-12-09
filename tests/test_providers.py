import pytest

from app.providers.didit import DiditVerificationProvider
from app.providers.payments import PaymentProvider
from app.providers.paystack import PaystackPaymentProvider
from app.providers.registry import get_region_router
from app.providers.router import UnsupportedCountry
from app.providers.types import KycCheckStatus, Money, TransferStatus
from app.providers.verification import VerificationProvider


def test_normalized_status_sets_match_the_scope() -> None:
    assert {s.value for s in KycCheckStatus} == {"pending", "in_review", "approved", "rejected"}
    assert {s.value for s in TransferStatus} == {"pending", "success", "failed", "retrying"}


def test_only_success_and_failed_are_final() -> None:
    assert TransferStatus.SUCCESS.is_final and TransferStatus.FAILED.is_final
    assert not TransferStatus.PENDING.is_final and not TransferStatus.RETRYING.is_final


def test_money_rejects_floats() -> None:
    assert Money(150_000_00).amount_minor == 15_000_000
    with pytest.raises(TypeError):
        Money(1500.50)  # type: ignore[arg-type]


def test_router_returns_port_implementations_for_nigeria() -> None:
    router = get_region_router()
    assert isinstance(router.verification_for("ng"), VerificationProvider)
    assert isinstance(router.payments_for("NG"), PaymentProvider)
    assert router.supported_countries == {"NG"}


def test_router_rejects_unsupported_country() -> None:
    with pytest.raises(UnsupportedCountry):
        get_region_router().verification_for("US")


def test_adapters_implement_every_port_method() -> None:
    # ABCs refuse to instantiate a class that is missing an abstract method.
    DiditVerificationProvider()
    PaystackPaymentProvider()
