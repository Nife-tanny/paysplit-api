"""The signed-in customer's own account (/v1/me): profile, onboarding progress, eligibility and limits.

FR-02: the dashboard shows which onboarding steps are incomplete and what to do
next. FR-03: country + phone. FR-06: which actions are blocked, and why.
"""

from typing import Annotated

from fastapi import APIRouter, Depends

from app.api.auth import E401, E403
from app.api.deps import Ctx, CurrentUser, DbSession
from app.core.config import get_settings
from app.core.errors import ErrorResponse
from app.core.rate_limit import RateLimit
from app.models.kyc import KycStatus
from app.models.user import User
from app.providers.registry import get_verification_router
from app.providers.router import RegionRouter
from app.schemas.common import Money
from app.schemas.profile import (
    ActionEligibility,
    CountryResponse,
    EligibilityResponse,
    LimitsResponse,
    MeResponse,
    OnboardingResponse,
    OnboardingStep,
    ProfileResponse,
    SalaryDateRequest,
    SalaryDateResponse,
    UpdateProfileRequest,
)
from app.services import limits, profile, salary_date
from app.services.eligibility import ACTION_LABELS, ALLOWED_BEFORE_KYC, RestrictedAction, blocker_for
from app.services.kyc import NEXT_STEPS, STATUS_LABELS

router = APIRouter(prefix="/v1", tags=["Me"])

Router = Annotated[RegionRouter, Depends(get_verification_router)]
AUTH_ERRORS = {**E401, **E403}


def _onboarding(user: User) -> OnboardingResponse:
    steps = [
        OnboardingStep(step="email_verification", done=user.is_email_verified),
        OnboardingStep(step="profile", done=user.has_profile),
        OnboardingStep(step="identity_verification", done=user.is_kyc_approved),
    ]
    blocker = blocker_for(user)
    return OnboardingResponse(steps=steps, next_step=blocker.next_step if blocker else None, complete=blocker is None)


def _me(user: User) -> MeResponse:
    status = KycStatus(user.kyc_status)
    return MeResponse(
        id=user.id,
        email=user.email,
        first_name=user.first_name,
        last_name=user.last_name,
        email_verified=user.is_email_verified,
        created_at=user.created_at,
        profile=ProfileResponse(
            country=user.country,
            phone=user.phone_e164,
            completed=user.has_profile,
            completed_at=user.profile_completed_at,
        ),
        kyc_status=status,
        kyc_status_label=STATUS_LABELS[status],
        onboarding=_onboarding(user),
    )


@router.get(
    "/me",
    response_model=MeResponse,
    responses=AUTH_ERRORS,
    summary="My account, profile and onboarding progress (FR-02)",
)
def me(current: CurrentUser) -> MeResponse:
    return _me(current.account)


@router.get(
    "/countries",
    response_model=list[CountryResponse],
    summary="Countries PaySplit supports (for the profile form)",
    description="Only countries with a verification and a payment provider are listed. Nigeria at launch.",
)
def list_countries(region_router: Router) -> list[CountryResponse]:
    return [
        CountryResponse(code=c.code, name=c.name, calling_code=c.calling_code, id_types=list(c.id_types))
        for c in profile.supported_countries(region_router.supported_countries)
    ]


@router.put(
    "/me/profile",
    response_model=MeResponse,
    responses={
        **AUTH_ERRORS,
        409: {"model": ErrorResponse, "description": "country_locked: verification already started"},
    },
    summary="Set my country and phone number (FR-03)",
    description=(
        "Both fields are required. The phone must be a valid mobile number for the country "
        "(`invalid_phone` otherwise) and is stored in E.164 format. Unsupported countries answer "
        "`country_not_supported`. The country can't change once identity verification has started."
    ),
    dependencies=[Depends(RateLimit("profile_update", limit=20, window_seconds=60))],
)
def update_profile(
    body: UpdateProfileRequest, current: CurrentUser, db: DbSession, ctx: Ctx, region_router: Router
) -> MeResponse:
    user = profile.update_profile(
        db,
        ctx,
        current.account,
        country=body.country,
        phone=body.phone,
        allowed_countries=region_router.supported_countries,
    )
    return _me(user)


@router.get(
    "/me/eligibility",
    response_model=EligibilityResponse,
    responses=AUTH_ERRORS,
    summary="What I can and can't do yet, and my limits (FR-06)",
    description=(
        "Lists every restricted financial action with whether it is allowed, the error code the "
        "endpoint would return, and the next step to unlock it. Limits are per verification tier."
    ),
)
def eligibility(current: CurrentUser) -> EligibilityResponse:
    user = current.account
    blocker = blocker_for(user)
    tier = limits.limits_for(user)
    return EligibilityResponse(
        kyc_status=KycStatus(user.kyc_status),
        allowed_before_verification=ALLOWED_BEFORE_KYC,
        restricted_actions=[
            ActionEligibility(
                action=action.value,
                label=ACTION_LABELS[action],
                allowed=blocker is None,
                reason_code=blocker.code if blocker else None,
                next_step=blocker.next_step if blocker else NEXT_STEPS[KycStatus(user.kyc_status)],
            )
            for action in RestrictedAction
        ],
        limits=LimitsResponse(
            tier=tier.tier,
            label=tier.label,
            single_transfer_max=Money.of(tier.single_transfer_max_kobo, limits.CURRENCY),
            daily_transfer_max=Money.of(tier.daily_transfer_max_kobo, limits.CURRENCY),
            single_salary_payin_max=Money.of(tier.single_salary_payin_max_kobo, limits.CURRENCY),
            note="Approval doesn't bypass limits or balance checks. Daily limits reset at midnight Lagos time.",
        ),
    )


SALARY_DATE_NOTE = (
    "An estimate for planning only. PaySplit never splits on this date alone: splits run only after a salary "
    "payment is confirmed by the provider. If salary hasn't arrived by then, it is still awaited."
)


def _salary_date(user: User) -> SalaryDateResponse:
    day = user.expected_salary_day
    next_date = salary_date.next_expected_date(day, salary_date.today_in_lagos()) if day else None
    return SalaryDateResponse(
        day_of_month=day,
        next_expected_salary_date=next_date,
        next_expected_split_date=next_date,
        timezone=get_settings().timezone,
        note=SALARY_DATE_NOTE if day else "Set the day you usually get paid: PUT /v1/me/salary-date.",
    )


@router.get(
    "/me/salary-date",
    response_model=SalaryDateResponse,
    responses=AUTH_ERRORS,
    summary="My expected salary date (FR-08)",
    description="The next date the chosen day falls on, in Lagos time (last day of the month if shorter).",
)
def get_salary_date(current: CurrentUser) -> SalaryDateResponse:
    return _salary_date(current.account)


@router.put(
    "/me/salary-date",
    response_model=SalaryDateResponse,
    responses=AUTH_ERRORS,
    summary="Set my expected salary date (FR-08)",
    description="Day of the month, 1-31. Display only: it never triggers a split. Allowed before KYC.",
    dependencies=[Depends(RateLimit("salary_date_update", limit=20, window_seconds=60))],
)
def set_salary_date(body: SalaryDateRequest, current: CurrentUser, db: DbSession, ctx: Ctx) -> SalaryDateResponse:
    return _salary_date(salary_date.set_expected_day(db, ctx, current.account, body.day_of_month))
