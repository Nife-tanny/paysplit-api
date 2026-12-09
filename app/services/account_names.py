"""Account-name checks with a database cache (FR-12, Nife's stage 4 design).

Order of work for "whose account is 044 / 0690000031?":
1. Per-user rate limit. Name lookup is an "oracle": without a limit, someone could
   type thousands of account numbers and harvest the names behind them.
2. The cache table (resolved_account_names). If any user's earlier lookup found this
   account, use that answer: no provider call. Each account is looked up ONCE.
3. The resolver chain (Flutterwave, then Paystack; see FallbackAccountNameResolver).
   - a name comes back  -> store it in the cache, return "verified";
   - the account doesn't exist -> 422 account_not_found (the user fixes the number);
   - no provider could answer -> return "unverified" (the beneficiary can still be
     saved; the name is checked again later). An outage is never cached.

This module only knows the AccountNameResolver PORT, never a concrete provider.
"""

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.logging import get_logger
from app.core.rate_limit import limiter
from app.models.beneficiary import NameStatus, ResolvedAccountName
from app.providers.account_lookup import AccountLookupUnavailable, AccountNameResolver, AccountNotFound

logger = get_logger(__name__)

# Generous for real use (a few beneficiaries a month), far too low for harvesting names.
USER_LOOKUPS_PER_HOUR = 30


@dataclass(frozen=True)
class NameCheck:
    status: NameStatus
    account_name: str | None
    provider: str | None  # which provider confirmed the name (also for cached answers)
    from_cache: bool

    @property
    def verified(self) -> bool:
        return self.status is NameStatus.VERIFIED


def _enforce_user_limit(user_id: uuid.UUID) -> None:
    if not get_settings().rate_limit_enabled:
        return
    retry_after = limiter.hit(f"account_lookup_user:{user_id}", USER_LOOKUPS_PER_HOUR, 3600)
    if retry_after is not None:
        raise AppError(
            "rate_limited",
            "Too many account lookups. Please wait and try again.",
            status_code=429,
            headers={"Retry-After": str(retry_after)},
        )


def cached_name(db: Session, bank_code: str, account_number: str) -> ResolvedAccountName | None:
    return db.scalars(
        select(ResolvedAccountName).where(
            ResolvedAccountName.bank_code == bank_code, ResolvedAccountName.account_number == account_number
        )
    ).one_or_none()


def _store(db: Session, bank_code: str, account_number: str, account_name: str, provider: str) -> None:
    # ON CONFLICT DO NOTHING: if two users look up the same account at the same moment,
    # the first answer is kept and neither request fails.
    db.execute(
        insert(ResolvedAccountName)
        .values(
            id=uuid.uuid4(),
            bank_code=bank_code,
            account_number=account_number,
            account_name=account_name,
            provider=provider,
        )
        .on_conflict_do_nothing(index_elements=["bank_code", "account_number"])
    )
    db.commit()


async def check_account_name(
    db: Session, user_id: uuid.UUID, bank_code: str, account_number: str, resolver: AccountNameResolver
) -> NameCheck:
    """Return the account holder's name (verified) or an "unverified" result. Raises 422 if the account is invalid."""
    _enforce_user_limit(user_id)

    cached = await run_in_threadpool(cached_name, db, bank_code, account_number)
    if cached is not None:
        return NameCheck(NameStatus.VERIFIED, cached.account_name, cached.provider, from_cache=True)

    try:
        resolved = await resolver.resolve(account_number, bank_code)
    except AccountNotFound as exc:
        raise AppError(
            "account_not_found",
            "We couldn't find this account at the selected bank. Check the account number and the bank.",
            status_code=422,
        ) from exc
    except AccountLookupUnavailable as exc:
        # No account number in the log: only the bank code and the reason.
        logger.warning("account_lookup_unavailable", bank_code=bank_code, reason=str(exc))
        return NameCheck(NameStatus.UNVERIFIED, None, None, from_cache=False)

    provider = resolved.provider or resolver.name
    await run_in_threadpool(_store, db, bank_code, account_number, resolved.account_name, provider)
    return NameCheck(NameStatus.VERIFIED, resolved.account_name, provider, from_cache=False)
