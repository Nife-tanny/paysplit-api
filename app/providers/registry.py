"""Wiring: the ONE place that knows which concrete adapter serves which country.

Everything else asks the router for "the verification provider for NG" and
gets back something that fits the port, without importing the adapter.
"""

from functools import lru_cache

from app.core.config import get_settings
from app.providers.brevo import BrevoEmailSender
from app.providers.didit import DiditVerificationProvider
from app.providers.email import EmailSender
from app.providers.payments import PaymentProvider
from app.providers.paystack import PaystackPaymentProvider
from app.providers.router import RegionRouter
from app.providers.verification import VerificationProvider


def build_didit() -> DiditVerificationProvider:
    return DiditVerificationProvider(webhook_secret=get_settings().didit_webhook_secret)


def build_paystack() -> PaystackPaymentProvider:
    return PaystackPaymentProvider(secret_key=get_settings().paystack_secret_key)


@lru_cache
def get_region_router() -> RegionRouter:
    return RegionRouter(verification={"NG": build_didit}, payments={"NG": build_paystack})


# Webhooks arrive per provider (each provider has its own URL), not per country.
WEBHOOK_PROVIDERS = {"didit": build_didit, "paystack": build_paystack}


def get_webhook_provider(name: str) -> VerificationProvider | PaymentProvider | None:
    factory = WEBHOOK_PROVIDERS.get(name)
    return factory() if factory else None


# Email is not regional: one sender for the whole platform. Tests replace this
# with an InMemoryEmailSender via FastAPI's dependency_overrides.
def get_email_sender() -> EmailSender:
    settings = get_settings()
    return BrevoEmailSender(api_key=settings.brevo_api_key, sender_email=settings.brevo_sender_email)
