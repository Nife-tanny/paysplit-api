"""The account-name lookup port (FR-12).

Before a beneficiary is saved, PaySplit asks a provider "whose account is
this?" and shows the name to the user to confirm. That stops money going to a
mistyped account number.

Why lookup has its OWN port instead of living in PaymentProvider: on Dec 9
Flutterwave's test-mode lookup was down for hours while Paystack's worked. A
separate port lets lookup use a different provider from payouts. Since stage 4
the registry chains them: Flutterwave first, Paystack as the fallback
(ACCOUNT_LOOKUP_PROVIDER / ACCOUNT_LOOKUP_FALLBACK), see FallbackAccountNameResolver.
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


class FallbackAccountNameResolver(AccountNameResolver):
    """Asks a list of resolvers in order and returns the first name found (stage 4, Nife's design).

    Flutterwave first (the provider that will pay the beneficiary), Paystack second.

    How the answers combine:
    - any resolver returns a name -> that name wins (the others are not asked);
    - no name, and the FIRST (primary) resolver said "this account doesn't exist" -> AccountNotFound,
      so the user fixes the number (FR-12: invalid details block creation);
    - no name otherwise (primary unavailable; a fallback's "not found" or outage) ->
      AccountLookupUnavailable. The service then saves the beneficiary as "name unverified"
      instead of blocking the user (Nife's stage 4 rule).

    Why only the primary's "not found" is final: the fallback is there for when the primary is down,
    and Paystack's test mode can't look up most real accounts (it answers "not found" for them).
    Letting its "not found" block the user would turn a Flutterwave outage into a wrong "your account
    number is wrong" error.

    A "not found" from the first resolver does NOT stop the chain: in test mode Flutterwave only
    knows its own test accounts, so Paystack gets a chance to confirm a real account.
    """

    def __init__(self, resolvers: list[AccountNameResolver]) -> None:
        if not resolvers:
            raise ValueError("At least one resolver is required")
        self.resolvers = resolvers
        self.name = "+".join(r.name for r in resolvers)

    async def resolve(self, account_number: str, bank_code: str) -> ResolvedAccount:
        primary = self.resolvers[0]
        primary_said_not_found = False
        not_found_by: list[str] = []
        for resolver in self.resolvers:
            try:
                account = await resolver.resolve(account_number, bank_code)
            except AccountNotFound:
                not_found_by.append(resolver.name)
                primary_said_not_found = primary_said_not_found or resolver is primary
                continue
            except AccountLookupUnavailable:
                continue
            return ResolvedAccount(
                account_name=account.account_name,
                account_number=account.account_number,
                bank_code=account.bank_code,
                provider=resolver.name,
            )
        if primary_said_not_found:
            raise AccountNotFound(f"Account not found by {', '.join(not_found_by)}")
        if not_found_by:
            # Primary couldn't answer; only a fallback said "not found": not proof enough to block.
            raise AccountLookupUnavailable(
                f"{primary.name} unavailable; {', '.join(not_found_by)} found no match (not final)"
            )
        raise AccountLookupUnavailable("No account lookup provider could answer")
