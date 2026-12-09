"""Wiring: the ONE place that knows which concrete adapter serves which country.

Everything else asks the router for "the verification provider for NG" and
gets back something that fits the port, without importing the adapter.
"""

from collections.abc import Callable
from functools import lru_cache

from app.core.config import get_settings
from app.providers.account_lookup import AccountNameResolver, FallbackAccountNameResolver
from app.providers.brevo import BrevoEmailSender
from app.providers.didit import DiditVerificationProvider
from app.providers.email import EmailSender
from app.providers.flutterwave import FlutterwaveAccountNameResolver, FlutterwavePaymentProvider
from app.providers.flutterwave_v4 import FlutterwaveV4Payouts
from app.providers.payments import PaymentProvider
from app.providers.paystack import PaystackAccountNameResolver, PaystackPaymentProvider
from app.providers.router import RegionRouter
from app.providers.verification import VerificationProvider


def build_didit() -> DiditVerificationProvider:
    settings = get_settings()
    return DiditVerificationProvider(
        webhook_secret=settings.didit_webhook_secret,
        api_key=settings.didit_api_key,
        workflow_id=settings.didit_workflow_id,
        base_url=settings.didit_base_url,
    )


def build_paystack() -> PaystackPaymentProvider:
    return PaystackPaymentProvider(secret_key=get_settings().paystack_secret_key)


def build_flutterwave() -> FlutterwavePaymentProvider:
    settings = get_settings()
    v4_payouts = None
    if settings.flutterwave_payout_api == "v4":
        # Payouts only, through Flutterwave's v4 developer sandbox (decisions.md, Dec 9).
        v4_payouts = FlutterwaveV4Payouts(
            settings.flutterwave_v4_client_id,
            settings.flutterwave_v4_client_secret,
            base_url=settings.flutterwave_v4_base_url,
            token_url=settings.flutterwave_v4_token_url,
            test_transfer_mock=settings.flutterwave_test_transfer_mock,
            proxy_url=settings.fixie_url,
            use_proxy=settings.flutterwave_v4_use_proxy,
        )
    return FlutterwavePaymentProvider(
        secret_key=settings.flutterwave_secret_key,
        webhook_hash=settings.flutterwave_secret_hash,
        transfer_proxy_url=settings.fixie_url,  # transfers ONLY; None = transfers are refused, never sent direct
        test_transfer_mock=settings.flutterwave_test_transfer_mock,
        v4_payouts=v4_payouts,
        v4_webhook_hash=settings.flutterwave_v4_secret_hash,
    )


@lru_cache
def get_region_router() -> RegionRouter:
    # Nigeria: Didit for KYC, Flutterwave for salary accounts and payouts (decided Dec 9).
    return RegionRouter(verification={"NG": build_didit}, payments={"NG": build_flutterwave})


def _lookup_adapter(name: str) -> AccountNameResolver:
    settings = get_settings()
    if name == "flutterwave":
        return FlutterwaveAccountNameResolver(secret_key=settings.flutterwave_secret_key)
    return PaystackAccountNameResolver(secret_key=settings.paystack_secret_key)


def get_account_name_resolver() -> AccountNameResolver:
    """Beneficiary account lookup (FR-12): ACCOUNT_LOOKUP_PROVIDER first, then ACCOUNT_LOOKUP_FALLBACK."""
    settings = get_settings()
    names = [settings.account_lookup_provider]
    if settings.account_lookup_fallback not in ("none", settings.account_lookup_provider):
        names.append(settings.account_lookup_fallback)
    return FallbackAccountNameResolver([_lookup_adapter(name) for name in names])


def get_payment_router() -> RegionRouter:
    """FastAPI dependency for endpoints that need the payment provider (bank list, stage 5+)."""
    return get_region_router()


def get_verification_router() -> RegionRouter:
    """FastAPI dependency for the KYC endpoints. Tests replace it with a fake provider."""
    return get_region_router()


# Webhooks arrive per provider (each provider has its own URL), not per country.
# Paystack is only the fallback for account-name lookup, so it has no webhook route (decisions.md).
WEBHOOK_PROVIDERS = {"didit": build_didit, "flutterwave": build_flutterwave}


def get_webhook_provider(name: str) -> VerificationProvider | PaymentProvider | None:
    factory = WEBHOOK_PROVIDERS.get(name)
    return factory() if factory else None


def get_webhook_lookup() -> Callable[[str], VerificationProvider | PaymentProvider | None]:
    """FastAPI dependency: how the webhook route finds an adapter. Tests swap in fakes."""
    return get_webhook_provider


# Email is not regional: one sender for the whole platform. Tests replace this
# with an InMemoryEmailSender via FastAPI's dependency_overrides.
def get_email_sender() -> EmailSender:
    settings = get_settings()
    return BrevoEmailSender(api_key=settings.brevo_api_key, sender_email=settings.brevo_sender_email)
