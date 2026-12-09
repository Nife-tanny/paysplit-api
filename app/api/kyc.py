"""Identity verification endpoints (/v1/kyc). FR-04, FR-05.

These endpoints are `async` because they call the provider over the network
and the provider adapters are async. Database work is handed to a worker thread
with `run_in_threadpool`, because our database driver is synchronous and would
otherwise block every other request while it waits.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends
from starlette.concurrency import run_in_threadpool

from app.api.auth import E401, E403
from app.api.deps import Ctx, CurrentUser, DbSession
from app.core.config import get_settings
from app.core.errors import AppError, ErrorResponse
from app.core.logging import get_logger
from app.core.rate_limit import RateLimit
from app.models.kyc import KycStatus, KycVerification
from app.providers.registry import get_verification_router
from app.providers.router import RegionRouter, UnsupportedCountry
from app.providers.types import ProviderError
from app.schemas.kyc import (
    KycReturnResponse,
    KycStatusResponse,
    KycVerificationResponse,
    RefreshKycResponse,
    StartKycRequest,
    StartKycResponse,
)
from app.services import kyc

router = APIRouter(prefix="/v1/kyc", tags=["Identity verification (KYC)"])
logger = get_logger(__name__)

Router = Annotated[RegionRouter, Depends(get_verification_router)]
AUTH_ERRORS = {**E401, **E403}
E409 = {409: {"model": ErrorResponse, "description": "Can't start now (see `error.code`)"}}
E503 = {503: {"model": ErrorResponse, "description": "The verification provider is unavailable; try again later"}}


def _provider_unavailable() -> AppError:
    return AppError(
        "kyc_provider_unavailable",
        "Identity verification is temporarily unavailable. Please try again in a few minutes.",
        status_code=503,
        headers={"Retry-After": "60"},
    )


def _verification(v: KycVerification) -> KycVerificationResponse:
    state = v.session_state
    return KycVerificationResponse(
        id=v.id,
        provider=v.provider,
        provider_session_id=v.provider_session_id,
        state=state,
        check_status=state.check_status,
        provider_status=v.provider_status,
        requested_id_type=v.requested_id_type,
        decline_reason=v.decline_reason,
        created_at=v.created_at,
        updated_at=v.updated_at,
        decided_at=v.decided_at,
        expires_at=v.expires_at,
    )


def _callback_url() -> str:
    settings = get_settings()
    return settings.kyc_callback_url or f"{settings.base_url}/v1/kyc/return"


@router.post(
    "/sessions",
    response_model=StartKycResponse,
    responses={**AUTH_ERRORS, **E409, **E503},
    summary="Start or resume identity verification (FR-04)",
    description=(
        "Returns a link to the provider's secure page, where you choose BVN or NIN, enter it, and do the "
        "liveness (selfie) check. PaySplit never receives the number or the images. If you already have an "
        "unfinished verification, the same link is returned (`resumed: true`) instead of starting over. "
        "Errors: `profile_incomplete`, `kyc_already_approved`, `kyc_in_review`, `kyc_attempts_exhausted` (409); "
        "`kyc_provider_unavailable` (503). Your status changes when the provider reports the result."
    ),
    dependencies=[Depends(RateLimit("kyc_start", limit=10, window_seconds=3600))],
)
async def start_verification(
    current: CurrentUser, db: DbSession, ctx: Ctx, region_router: Router, body: StartKycRequest | None = None
) -> StartKycResponse:
    user = current.account
    id_type = body.id_type if body else None
    # Read what we need now: after the next step ends its transaction, reading the user
    # again would mean a database call on the event loop.
    user_id, country = str(user.id), user.country or ""

    existing = await run_in_threadpool(kyc.check_can_start, db, user)
    if existing is not None:
        verification, resumed = existing, True
    else:
        try:
            provider = region_router.verification_for(country)
            session = await provider.start_kyc(user_id, country, id_type=id_type, callback_url=_callback_url())
        except UnsupportedCountry as exc:
            raise AppError("country_not_supported", "Verification isn't available in your country.", 422) from exc
        except ProviderError as exc:
            logger.warning("kyc_provider_error", operation="start", reason=str(exc))
            raise _provider_unavailable() from exc
        verification, resumed = await run_in_threadpool(kyc.record_started_session, db, ctx, user, session, id_type)

    return await run_in_threadpool(_start_response, verification, resumed, current)


def _start_response(verification: KycVerification, resumed: bool, current: CurrentUser) -> StartKycResponse:
    return StartKycResponse(
        verification_id=verification.id,
        kyc_status=KycStatus(current.account.kyc_status),
        hosted_url=verification.hosted_url,
        expires_at=verification.expires_at,
        resumed=resumed,
        next_step="Open hosted_url and follow the steps. Your status updates automatically when you finish.",
    )


def _status_response(db: DbSession, current: CurrentUser) -> KycStatusResponse:
    user = current.account
    history = kyc.list_verifications(db, user.id)
    latest = history[0] if history else None
    used = kyc.attempts_used(db, user.id)
    status = KycStatus(user.kyc_status)
    return KycStatusResponse(
        kyc_status=status,
        kyc_status_label=kyc.STATUS_LABELS[status],
        next_step=kyc.NEXT_STEPS[status],
        reason_message=kyc.reason_message(latest),
        can_start_new=kyc.can_start_new(user, latest, used),
        resume_url=latest.hosted_url if latest is not None and kyc.is_resumable(latest) else None,
        attempts_used=used,
        attempts_allowed=get_settings().kyc_max_attempts,
        current=_verification(latest) if latest else None,
        history=[_verification(v) for v in history],
    )


@router.get(
    "",
    response_model=KycStatusResponse,
    responses=AUTH_ERRORS,
    summary="My verification status and next step (FR-05)",
    description=(
        "Statuses: not_started, in_progress, pending_review, action_required, approved, rejected, "
        "reverification_required. Pending review is never shown as approved. Identity numbers are never "
        "returned because PaySplit never stores them."
    ),
)
def get_status(current: CurrentUser, db: DbSession) -> KycStatusResponse:
    return _status_response(db, current)


@router.post(
    "/refresh",
    response_model=RefreshKycResponse,
    responses={**AUTH_ERRORS, 409: {"model": ErrorResponse, "description": "kyc_not_started"}, **E503},
    summary="Ask the provider for my latest result now",
    description=(
        "Results normally arrive by webhook within seconds. If one was missed (the provider retries only "
        "twice), this asks the provider directly and applies the answer with the same rules as a webhook."
    ),
    dependencies=[Depends(RateLimit("kyc_refresh", limit=20, window_seconds=60))],
)
async def refresh_status(current: CurrentUser, db: DbSession, ctx: Ctx, region_router: Router) -> RefreshKycResponse:
    user = current.account
    country = user.country or ""
    latest = await run_in_threadpool(kyc.latest_verification, db, user.id)
    if latest is None:
        raise AppError("kyc_not_started", "You haven't started identity verification yet.", status_code=409)
    verification_id, session_id = latest.id, latest.provider_session_id
    await run_in_threadpool(db.rollback)  # no transaction stays open during the provider call

    try:
        result = await region_router.verification_for(country).get_status(session_id)
    except (ProviderError, UnsupportedCountry) as exc:
        logger.warning("kyc_provider_error", operation="refresh", reason=str(exc))
        raise _provider_unavailable() from exc

    outcome = await run_in_threadpool(kyc.apply_refresh, db, ctx, verification_id, result)
    return await run_in_threadpool(_refresh_response, db, current, verification_id, outcome)


def _refresh_response(
    db: DbSession, current: CurrentUser, verification_id: uuid.UUID, outcome: str
) -> RefreshKycResponse:
    verification = db.get(KycVerification, verification_id)
    assert verification is not None  # noqa: S101
    return RefreshKycResponse(
        kyc_status=KycStatus(current.account.kyc_status), outcome=outcome, current=_verification(verification)
    )


@router.get(
    "/return",
    response_model=KycReturnResponse,
    summary="Where the provider sends your browser after verification",
    description=(
        "A plain landing page for the end of the hosted flow (there is no PaySplit web app in this project). "
        "The query string the provider adds is ignored on purpose: anyone can type a URL, so the real result "
        "only ever comes from the signed webhook or from the provider's API."
    ),
)
def verification_return() -> KycReturnResponse:
    return KycReturnResponse(
        message="Thanks! You can close this page. Your verification status will update in PaySplit shortly."
    )
