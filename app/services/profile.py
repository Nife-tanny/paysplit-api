"""Profile setup: country and phone number (FR-03).

Why the country matters: it decides which identity checks apply (FR-04) and
which provider the region router picks. That is also why the country is locked
once verification has started: switching country halfway would let someone
dodge the checks of the country they started in.

Phone numbers are checked with Google's libphonenumber rules (the `phonenumbers`
package): the number must be a real, valid MOBILE number for the chosen country.
We store it in E.164 format ("+2348031234567"), the one international format
every SMS or payment provider accepts, so "0803 123 4567" and "+234 803 123 4567"
are saved identically.
"""

from dataclasses import dataclass

import phonenumbers
from phonenumbers import PhoneNumberType
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.db.base import utcnow
from app.models.kyc import KycStatus
from app.models.user import User
from app.services import audit
from app.services.audit import RequestContext


@dataclass(frozen=True)
class CountryInfo:
    code: str
    name: str
    calling_code: str
    id_types: tuple[str, ...]  # identifiers accepted for KYC (FR-04: Nigeria = BVN or NIN)


# Countries PaySplit knows how to describe. A country is only OFFERED if the region
# router also has providers for it (PRD §13: launch only supported markets).
KNOWN_COUNTRIES: dict[str, CountryInfo] = {
    "NG": CountryInfo(code="NG", name="Nigeria", calling_code="+234", id_types=("bvn", "nin")),
}

# Landlines can't receive SMS or be used for most account recovery flows.
_ALLOWED_PHONE_TYPES = {PhoneNumberType.MOBILE, PhoneNumberType.FIXED_LINE_OR_MOBILE}


def supported_countries(router_countries: set[str]) -> list[CountryInfo]:
    return [info for code, info in sorted(KNOWN_COUNTRIES.items()) if code in router_countries]


def normalize_phone(raw: str, country: str) -> str:
    """Return the number in E.164, or raise a 422 explaining what's wrong (without echoing it)."""
    try:
        number = phonenumbers.parse(raw, country)
    except phonenumbers.NumberParseException as exc:
        raise _invalid_phone(country) from exc
    if (
        not phonenumbers.is_valid_number(number)
        or phonenumbers.region_code_for_number(number) != country
        or phonenumbers.number_type(number) not in _ALLOWED_PHONE_TYPES
    ):
        raise _invalid_phone(country)
    return phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164)


def _invalid_phone(country: str) -> AppError:
    info = KNOWN_COUNTRIES.get(country)
    example = " e.g. 0803 123 4567 or +234 803 123 4567" if country == "NG" else ""
    name = info.name if info else country
    return AppError(
        "invalid_phone",
        f"Enter a valid {name} mobile number{example}.",
        status_code=422,
        details=[{"field": "phone", "message": "Not a valid mobile number for the selected country."}],
    )


def update_profile(
    db: Session, ctx: RequestContext, user: User, *, country: str, phone: str, allowed_countries: set[str]
) -> User:
    country = country.strip().upper()
    if country not in allowed_countries or country not in KNOWN_COUNTRIES:
        raise AppError(
            "country_not_supported",
            "PaySplit is not available in this country yet.",
            status_code=422,
            details={"supported_countries": sorted(allowed_countries & KNOWN_COUNTRIES.keys())},
        )

    # Lock the user row: a KYC session starting at the same moment can't slip in
    # between our "has verification started?" check and the update.
    db.execute(select(User.id).where(User.id == user.id).with_for_update())
    db.refresh(user)

    if user.country and country != user.country and user.kyc_status != KycStatus.NOT_STARTED.value:
        raise AppError(
            "country_locked",
            "Your country can't be changed after identity verification has started. Contact support.",
            status_code=409,
        )

    phone_e164 = normalize_phone(phone, country)
    changed = [
        field
        for field, old, new in (("country", user.country, country), ("phone", user.phone_e164, phone_e164))
        if old != new
    ]
    if not changed:
        db.rollback()  # releases the row lock; nothing to save
        return user

    first_time = user.profile_completed_at is None
    user.country = country
    user.phone_e164 = phone_e164
    if first_time:
        user.profile_completed_at = utcnow()
    # Field NAMES only: the phone number itself never goes in the audit log.
    audit.record(
        db,
        ctx,
        "profile.completed" if first_time else "profile.updated",
        actor_type="user",
        actor_id=user.id,
        target_type="user",
        target_id=user.id,
        details={"fields": changed, "country": country},
    )
    db.commit()
    return user
