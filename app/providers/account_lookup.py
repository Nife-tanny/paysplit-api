"""The account-name lookup port (FR-12).

Before a beneficiary is saved, PaySplit asks a provider "whose account is
this?" and shows the name to the user to confirm. That stops money going to a
mistyped account number.

Why lookup has its OWN port instead of living in PaymentProvider: in test
mode the provider that pays out (Flutterwave) currently fails its lookup with
a 503, while Paystack's lookup works. A separate port lets us use one provider
for lookup and another for payouts, and switch back with one setting
(ACCOUNT_LOOKUP_PROVIDER) when Flutterwave's lookup recovers.
"""

from abc import ABC, abstractmethod

from app.providers.types import ResolvedAccount


class AccountLookupError(Exception):
    """Base class for lookup failures."""


class AccountNotFound(AccountLookupError):
    """The provider answered clearly: this bank + account number doesn't exist.

    Shown to the user as "check the account number" (FR-12: invalid details block creation).
    """


class AccountLookupUnavailable(AccountLookupError):
    """The provider couldn't answer (outage, timeout, daily test-mode limit).

    NOT the user's fault, and NOT proof the account is invalid: the user is asked
    to try again later instead of being told the account is wrong.
    """


class AccountNameResolver(ABC):
    name: str

    @abstractmethod
    async def resolve(self, account_number: str, bank_code: str) -> ResolvedAccount:
        """Return the account holder's name, or raise AccountNotFound / AccountLookupUnavailable."""
