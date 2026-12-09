"""The list of banks a beneficiary can be paid at (FR-12: "select a supported bank").

The list comes from the payment provider (Flutterwave for Nigeria), because only
banks the provider can pay are useful. It changes rarely, so it is kept in this
process's memory for a few hours instead of asking the provider on every request.

If the provider can't be reached and nothing is cached yet, a short built-in list
of major Nigerian banks is used, so adding a beneficiary isn't blocked by an outage.
The codes are the standard CBN bank codes that Flutterwave and Paystack both use.
"""

import threading
import time
from dataclasses import dataclass

from app.core.logging import get_logger
from app.providers.payments import PaymentProvider
from app.providers.types import Bank, ProviderError

logger = get_logger(__name__)

CACHE_SECONDS = 6 * 60 * 60

FALLBACK_BANKS: tuple[Bank, ...] = (
    Bank("044", "Access Bank"),
    Bank("023", "Citibank Nigeria"),
    Bank("050", "Ecobank Nigeria"),
    Bank("070", "Fidelity Bank"),
    Bank("011", "First Bank of Nigeria"),
    Bank("214", "First City Monument Bank"),
    Bank("058", "Guaranty Trust Bank"),
    Bank("030", "Heritage Bank"),
    Bank("082", "Keystone Bank"),
    Bank("076", "Polaris Bank"),
    Bank("221", "Stanbic IBTC Bank"),
    Bank("068", "Standard Chartered Bank"),
    Bank("232", "Sterling Bank"),
    Bank("032", "Union Bank of Nigeria"),
    Bank("033", "United Bank For Africa"),
    Bank("215", "Unity Bank"),
    Bank("035", "Wema Bank"),
    Bank("057", "Zenith Bank"),
)


@dataclass(frozen=True)
class BankList:
    banks: tuple[Bank, ...]
    source: str  # "provider" or "fallback"

    def find(self, code: str) -> Bank | None:
        return next((bank for bank in self.banks if bank.code == code), None)


class BankDirectory:
    """Holds the cached list. One instance per process (see `bank_directory` below)."""

    def __init__(self) -> None:
        self._cached: BankList | None = None
        self._fetched_at = 0.0
        self._lock = threading.Lock()

    async def get(self, provider: PaymentProvider) -> BankList:
        with self._lock:
            if self._cached is not None and time.monotonic() - self._fetched_at < CACHE_SECONDS:
                return self._cached
        try:
            banks = await provider.list_banks()
        except (ProviderError, NotImplementedError) as exc:
            logger.warning("bank_list_unavailable", provider=provider.name, reason=str(exc))
            with self._lock:
                # A stale provider list is better than the short built-in one.
                return self._cached or BankList(FALLBACK_BANKS, "fallback")
        fresh = BankList(tuple(banks), "provider")
        with self._lock:
            self._cached, self._fetched_at = fresh, time.monotonic()
        return fresh

    def clear(self) -> None:
        with self._lock:
            self._cached, self._fetched_at = None, 0.0


bank_directory = BankDirectory()
