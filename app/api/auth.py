"""Customer authentication endpoints (/v1/auth/...).

Rate limits are per client IP (see app/core/rate_limit.py). Emails are sent
in the background after the response.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Query, status

from app.api.deps import Ctx, CurrentUser, DbSession, Mailer
from app.core.errors import ErrorResponse
from app.core.rate_limit import RateLimit
from app.schemas.auth import (
    PASSWORD_RULES,
    ChangePasswordRequest,
    EmailOnlyRequest,
    MessageResponse,
    RefreshRequest,
    ResetPasswordRequest,
    SessionListResponse,
    SessionResponse,
    SignInRequest,
    SignUpRequest,
    TokenResponse,
    VerifyEmailRequest,
)
from app.services import auth, notifications
from app.services.auth import AccountKind, TokenPair
from app.services.emails import send_emails

router = APIRouter(prefix="/v1/auth", tags=["Auth"])

# Documented on every endpoint so clients know which errors to expect.
E400 = {400: {"model": ErrorResponse, "description": "Invalid or expired token / bad request"}}
E401 = {401: {"model": ErrorResponse, "description": "Not signed in, or session expired"}}
E403 = {403: {"model": ErrorResponse, "description": "Not allowed (e.g. email not verified)"}}
E429 = {429: {"model": ErrorResponse, "description": "Too many requests (see Retry-After header)"}}

CHECK_EMAIL = "If the details are valid, we've sent an email. Check your inbox (and spam folder)."


def token_response(pair: TokenPair) -> TokenResponse:
    return TokenResponse(
        access_token=pair.access_token,
        expires_in=pair.expires_in,
        refresh_token=pair.refresh_token,
        refresh_token_expires_at=pair.refresh_token_expires_at,
        session_id=pair.session_id,
    )


@router.post(
    "/signup",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=MessageResponse,
    responses=E429,
    summary="Create an account (FR-01)",
    description=(
        "Creates an unverified account and emails a verification link. "
        f"**Password rules:** {PASSWORD_RULES}\n\n"
        "The answer is the same whether or not the email already has an account, so this endpoint "
        "can't be used to find out who uses PaySplit. The existing owner is told by email instead."
    ),
    dependencies=[Depends(RateLimit("signup", limit=10, window_seconds=3600))],
)
def sign_up(
    body: SignUpRequest, db: DbSession, ctx: Ctx, mailer: Mailer, background: BackgroundTasks
) -> MessageResponse:
    messages = auth.sign_up(
        db, ctx, email=body.email, password=body.password, first_name=body.first_name, last_name=body.last_name
    )
    background.add_task(send_emails, mailer, messages)
    return MessageResponse(message="Account created. " + CHECK_EMAIL)


@router.post(
    "/verify-email",
    response_model=MessageResponse,
    responses={**E400, **E429},
    summary="Verify email with the token from the email (FR-01)",
    description=(
        "Send the verification code shown in the email (the same value as the link's `token=`). "
        "Using the same unexpired code again after it verified the account answers 200 and changes "
        "nothing; cancelled, expired or unknown codes answer 400 `invalid_token`."
    ),
    dependencies=[Depends(RateLimit("verify_email", limit=20, window_seconds=60))],
)
def verify_email(body: VerifyEmailRequest, db: DbSession, ctx: Ctx) -> MessageResponse:
    auth.verify_email(db, ctx, body.token)
    return MessageResponse(message="Email verified. You can now sign in.")


@router.get(
    "/verify-email",
    response_model=MessageResponse,
    responses={**E400, **E429},
    summary="Verify email by opening the link in the email",
    description=(
        "The link in the verification email points here, so it works without a frontend. Opening it "
        "uses the token (opening it again is still a harmless 200)."
    ),
    dependencies=[Depends(RateLimit("verify_email", limit=20, window_seconds=60))],
)
def verify_email_link(
    db: DbSession, ctx: Ctx, token: Annotated[str, Query(min_length=20, max_length=200)]
) -> MessageResponse:
    auth.verify_email(db, ctx, token)
    return MessageResponse(message="Email verified. You can now sign in.")


@router.post(
    "/resend-verification",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=MessageResponse,
    responses=E429,
    summary="Send a new verification email",
    description="At most 3 verification emails per account per hour. Same answer whether or not the email exists.",
    dependencies=[Depends(RateLimit("resend_verification", limit=5, window_seconds=3600))],
)
def resend_verification(
    body: EmailOnlyRequest, db: DbSession, ctx: Ctx, mailer: Mailer, background: BackgroundTasks
) -> MessageResponse:
    background.add_task(send_emails, mailer, auth.resend_verification(db, ctx, body.email))
    return MessageResponse(message=CHECK_EMAIL)


@router.post(
    "/login",
    response_model=TokenResponse,
    responses={**E401, **E403, **E429},
    summary="Sign in",
    description=(
        "Returns an access token (15 minutes) and a refresh token. "
        "After 5 wrong passwords in a row the account is locked for 15 minutes (429 `account_locked`). "
        "Unverified emails get 403 `email_not_verified`."
    ),
    dependencies=[Depends(RateLimit("login", limit=10, window_seconds=60))],
)
def login(body: SignInRequest, db: DbSession, ctx: Ctx, mailer: Mailer, background: BackgroundTasks) -> TokenResponse:
    pair = auth.sign_in(db, ctx, AccountKind.USER, email=body.email, password=body.password)
    # A sign-in from a new device writes a "new sign-in" security notice: email it right away.
    background.add_task(notifications.deliver_in_background, mailer)
    return token_response(pair)


@router.post(
    "/refresh",
    response_model=TokenResponse,
    responses={**E401, **E429},
    summary="Get new tokens with a refresh token",
    description=(
        "Each refresh token works once: the response contains a NEW refresh token. "
        "Using an old one again signs that session out (it means the token was copied)."
    ),
    dependencies=[Depends(RateLimit("refresh", limit=30, window_seconds=60))],
)
def refresh(body: RefreshRequest, db: DbSession, ctx: Ctx) -> TokenResponse:
    return token_response(auth.refresh_session(db, ctx, AccountKind.USER, body.refresh_token))


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT, responses=E401, summary="Sign out this session")
def logout(current: CurrentUser, db: DbSession, ctx: Ctx) -> None:
    auth.revoke_session(db, ctx, current.account, current.session, reason="logout")


@router.get("/sessions", response_model=SessionListResponse, responses=E401, summary="List my signed-in sessions")
def list_sessions(current: CurrentUser, db: DbSession) -> SessionListResponse:
    sessions = auth.list_active_sessions(db, current.account)
    return SessionListResponse(
        data=[
            SessionResponse.model_validate(s).model_copy(update={"current": s.id == current.session.id})
            for s in sessions
        ]
    )


@router.delete(
    "/sessions/{session_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={**E401, 404: {"model": ErrorResponse, "description": "No such session for this user"}},
    summary="Sign out one of my sessions (e.g. a lost phone)",
)
def revoke_session(session_id: uuid.UUID, current: CurrentUser, db: DbSession, ctx: Ctx) -> None:
    session = auth.get_own_session(db, current.account, session_id)
    auth.revoke_session(db, ctx, current.account, session, reason="revoked_by_user")


@router.post(
    "/password/forgot",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=MessageResponse,
    responses=E429,
    summary="Email a password reset code",
    description="Same answer whether or not the email exists. At most 3 reset emails per account per hour.",
    dependencies=[Depends(RateLimit("forgot_password", limit=5, window_seconds=3600))],
)
def forgot_password(
    body: EmailOnlyRequest, db: DbSession, ctx: Ctx, mailer: Mailer, background: BackgroundTasks
) -> MessageResponse:
    background.add_task(send_emails, mailer, auth.forgot_password(db, ctx, AccountKind.USER, body.email))
    return MessageResponse(message=CHECK_EMAIL)


@router.post(
    "/password/reset",
    response_model=MessageResponse,
    responses={**E400, **E429},
    summary="Set a new password with the reset code",
    description=f"Signs out every session. **Password rules:** {PASSWORD_RULES}",
    dependencies=[Depends(RateLimit("reset_password", limit=10, window_seconds=60))],
)
def reset_password(
    body: ResetPasswordRequest, db: DbSession, ctx: Ctx, mailer: Mailer, background: BackgroundTasks
) -> MessageResponse:
    messages = auth.reset_password(db, ctx, AccountKind.USER, token=body.token, new_password=body.new_password)
    background.add_task(send_emails, mailer, messages)
    return MessageResponse(message="Password updated. Please sign in with your new password.")


@router.post(
    "/password/change",
    response_model=MessageResponse,
    responses={**E400, **E401, **E429},
    summary="Change password while signed in",
    description="Needs the current password. Signs out all OTHER sessions.",
    dependencies=[Depends(RateLimit("change_password", limit=5, window_seconds=300))],
)
def change_password(
    body: ChangePasswordRequest,
    current: CurrentUser,
    db: DbSession,
    ctx: Ctx,
    mailer: Mailer,
    background: BackgroundTasks,
) -> MessageResponse:
    messages = auth.change_password(
        db,
        ctx,
        current.account,
        current.session,
        current_password=body.current_password,
        new_password=body.new_password,
    )
    background.add_task(send_emails, mailer, messages)
    return MessageResponse(message="Password changed. Other devices were signed out.")
