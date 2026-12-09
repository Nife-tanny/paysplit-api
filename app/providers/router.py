"""Region router: picks the right provider adapter for a user's country.

PaySplit launches in Nigeria only, so today every route leads to one adapter
per capability. The router still exists because the Scope asks for it
(Appendix B), and adding a country later becomes a one-line change here
instead of an edit to the split engine.
"""

from collections.abc import Callable, Mapping

from app.providers.payments import PaymentProvider
from app.providers.verification import VerificationProvider


class UnsupportedCountry(Exception):
    """No provider is configured for this country."""


class RegionRouter:
    def __init__(
        self,
        verification: Mapping[str, Callable[[], VerificationProvider]],
        payments: Mapping[str, Callable[[], PaymentProvider]],
    ) -> None:
        # Factories (not instances), so an adapter is only built when first needed.
        self._verification = {k.upper(): v for k, v in verification.items()}
        self._payments = {k.upper(): v for k, v in payments.items()}

    def verification_for(self, country_code: str) -> VerificationProvider:
        factory = self._verification.get(country_code.upper())
        if factory is None:
            raise UnsupportedCountry(f"No verification provider for country {country_code!r}")
        return factory()

    def payments_for(self, country_code: str) -> PaymentProvider:
        factory = self._payments.get(country_code.upper())
        if factory is None:
            raise UnsupportedCountry(f"No payment provider for country {country_code!r}")
        return factory()

    @property
    def payment_provider_names(self) -> set[str]:
        """Names of the providers that hold salary accounts (only their pay-in webhooks credit anyone)."""
        return {factory().name for factory in self._payments.values()}

    @property
    def supported_countries(self) -> set[str]:
        return set(self._verification) & set(self._payments)
