"""Admin authentication (/v1/admin/auth/...), FR-29.

Separate from customer auth on purpose:
- admins live in their own table and get tokens for a different audience
  ("paysplit:admin"), so a customer token is refused here (403) and an admin
  token is refused on customer endpoints;
- there is NO admin sign-up endpoint: admins are created with scripts/create_admin.py;
- admin sessions are shorter (12 hours) and rate limits are tighter.
"""

from fastapi import APIRouter, BackgroundTasks, Depends, status

from app.api.auth import CHECK_EMAIL, E400, E401, E403, E429, token_response
from app.api.deps import Ctx, CurrentAdmin, DbSession, Mailer
from app.core.rate_limit import RateLimit
from app.schemas.auth import (
    PASSWORD_RULES,
    AdminResponse,
    ChangePasswordRequest,
    EmailOnlyRequest,
    MessageResponse,
    RefreshRequest,
    ResetPasswordRequest,
    SignInRequest,
    TokenResponse,
)
from app.services import auth
from app.services.auth import AccountKind
from app.services.emails import send_emails

router = APIRouter(prefix="/v1/admin", tags=["Admin auth"])


@router.post(
    "/auth/login",
    response_model=TokenResponse,
    responses={**E401, **E403, **E429},
    summary="Admin sign in (FR-29)",
    dependencies=[Depends(RateLimit("admin_login", limit=5, window_seconds=60))],
)
def admin_login(body: SignInRequest, db: DbSession, ctx: Ctx) -> TokenResponse:
    return token_response(auth.sign_in(db, ctx, AccountKind.ADMIN, email=body.email, password=body.password))


@router.post(
    "/auth/refresh",
    response_model=TokenResponse,
    responses={**E401, **E429},
    summary="Admin: new tokens with a refresh token",
    dependencies=[Depends(RateLimit("admin_refresh", limit=30, window_seconds=60))],
)
def admin_refresh(body: RefreshRequest, db: DbSession, ctx: Ctx) -> TokenResponse:
    return token_response(auth.refresh_session(db, ctx, AccountKind.ADMIN, body.refresh_token))


@router.post("/auth/logout", status_code=status.HTTP_204_NO_CONTENT, responses=E401, summary="Admin sign out")
def admin_logout(current: CurrentAdmin, db: DbSession, ctx: Ctx) -> None:
    auth.revoke_session(db, ctx, current.account, current.session, reason="logout")


@router.post(
    "/auth/password/forgot",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=MessageResponse,
    responses=E429,
    summary="Admin: email a password reset code (FR-29)",
    dependencies=[Depends(RateLimit("admin_forgot_password", limit=5, window_seconds=3600))],
)
def admin_forgot_password(
    body: EmailOnlyRequest, db: DbSession, ctx: Ctx, mailer: Mailer, background: BackgroundTasks
) -> MessageResponse:
    background.add_task(send_emails, mailer, auth.forgot_password(db, ctx, AccountKind.ADMIN, body.email))
    return MessageResponse(message=CHECK_EMAIL)


@router.post(
    "/auth/password/reset",
    response_model=MessageResponse,
    responses={**E400, **E429},
    summary="Admin: set a new password with the reset code (FR-29)",
    description=f"Signs out every admin session. **Password rules:** {PASSWORD_RULES}",
    dependencies=[Depends(RateLimit("admin_reset_password", limit=10, window_seconds=60))],
)
def admin_reset_password(
    body: ResetPasswordRequest, db: DbSession, ctx: Ctx, mailer: Mailer, background: BackgroundTasks
) -> MessageResponse:
    messages = auth.reset_password(db, ctx, AccountKind.ADMIN, token=body.token, new_password=body.new_password)
    background.add_task(send_emails, mailer, messages)
    return MessageResponse(message="Password updated. Please sign in with your new password.")


@router.post(
    "/auth/password/change",
    response_model=MessageResponse,
    responses={**E400, **E401, **E429},
    summary="Admin: change password while signed in (FR-33)",
    dependencies=[Depends(RateLimit("admin_change_password", limit=5, window_seconds=300))],
)
def admin_change_password(
    body: ChangePasswordRequest,
    current: CurrentAdmin,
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


@router.get("/me", response_model=AdminResponse, responses={**E401, **E403}, summary="My admin account")
def admin_me(current: CurrentAdmin) -> AdminResponse:
    return AdminResponse.model_validate(current.account)
