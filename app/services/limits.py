"""Tiered transaction limits: unverified vs verified users (Scope §3, Backend brief).

Amounts proposed in stage 3 and approved by Nife on Dec 9 (the PRD leaves limits as an open decision, §14). Every amount
is in kobo. See docs/decisions.md for the reasoning and the CBN comparison.

| Tier                         | Beneficiary transfer (each) | Beneficiary transfers per day | One salary pay-in |
|------------------------------|-----------------------------|-------------------------------|-------------------|
| 0 Unverified                 | ₦0                          | ₦0                            | ₦0                |
| 1 Verified (BVN/NIN+liveness)| ₦1,000,000                  | ₦5,000,000                    | ₦20,000,000       |

Wallet allocations are internal ledger moves (money stays at PaySplit), so they
have no limit; they are only bounded by the salary actually available.

The functions here are PURE (no database): the caller passes in what was already
sent today. Stage 7 (payouts) calls check_transfer; stage 5 (pay-in) calls
payin_within_limit and holds an over-limit pay-in for review instead of splitting it.
"""

from dataclasses import dataclass
from datetime import datetime, time
from zoneinfo import ZoneInfo

from app.core.config import get_settings
from app.core.errors import AppError
from app.models.user import User
from app.schemas.common import format_kobo

NAIRA = 100  # kobo per naira
CURRENCY = "NGN"


@dataclass(frozen=True)
class TierLimits:
    tier: str
    label: str
    single_transfer_max_kobo: int
    daily_transfer_max_kobo: int
    single_salary_payin_max_kobo: int


UNVERIFIED = TierLimits(
    tier="tier_0_unverified",
    label="Unverified: set-up only, no money movement",
    single_transfer_max_kobo=0,
    daily_transfer_max_kobo=0,
    single_salary_payin_max_kobo=0,
)
VERIFIED = TierLimits(
    tier="tier_1_verified",
    label="Verified (BVN or NIN + liveness)",
    single_transfer_max_kobo=1_000_000 * NAIRA,
    daily_transfer_max_kobo=5_000_000 * NAIRA,
    single_salary_payin_max_kobo=20_000_000 * NAIRA,
)


def limits_for(user: User) -> TierLimits:
    return VERIFIED if user.is_kyc_approved else UNVERIFIED


def lagos_day_start(now: datetime) -> datetime:
    """Midnight (Africa/Lagos) of the day `now` falls in: daily limits reset at Lagos midnight, not UTC."""
    tz = ZoneInfo(get_settings().timezone)
    local = now.astimezone(tz)
    return datetime.combine(local.date(), time.min, tzinfo=tz)


def check_transfer(user: User, amount_kobo: int, sent_today_kobo: int) -> None:
    """Raise 422 if a beneficiary transfer of `amount_kobo` would break the user's limits."""
    if not isinstance(amount_kobo, int) or isinstance(amount_kobo, bool) or amount_kobo <= 0:
        raise ValueError("amount_kobo must be a positive int")
    limits = limits_for(user)
    remaining_today = max(0, limits.daily_transfer_max_kobo - sent_today_kobo)
    if amount_kobo > limits.single_transfer_max_kobo:
        raise _limit_error(
            "single_transfer_limit_exceeded",
            f"Each transfer can be at most {format_kobo(limits.single_transfer_max_kobo, CURRENCY)} for your tier.",
            limits,
            amount_kobo,
            remaining_today,
        )
    if amount_kobo > remaining_today:
        raise _limit_error(
            "daily_transfer_limit_exceeded",
            f"This would exceed your daily transfer limit of {format_kobo(limits.daily_transfer_max_kobo, CURRENCY)}.",
            limits,
            amount_kobo,
            remaining_today,
        )


def payin_within_limit(user: User, amount_kobo: int) -> bool:
    return 0 < amount_kobo <= limits_for(user).single_salary_payin_max_kobo


def _limit_error(code: str, message: str, limits: TierLimits, amount: int, remaining: int) -> AppError:
    return AppError(
        code,
        message,
        status_code=422,
        details={
            "tier": limits.tier,
            "requested_kobo": amount,
            "single_transfer_max_kobo": limits.single_transfer_max_kobo,
            "daily_transfer_max_kobo": limits.daily_transfer_max_kobo,
            "remaining_today_kobo": remaining,
        },
    )
