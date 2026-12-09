"""Shared endpoint dependencies: database session, request context, current user/admin.

`get_current_user` runs on EVERY protected customer endpoint (and
`get_current_admin` on admin endpoints). It checks, in order:
1. an `Authorization: Bearer <token>` header is present;
2. the JWT signature, expiry, issuer and audience are valid
   (a customer token on an admin endpoint fails here with 403);
3. the session in the token still exists, belongs to that account, isn't
   revoked or expired (this is what makes sign-out instant);
4. the account still exists and is active.
"""

from dataclasses import dataclass
from typing import Annotated

import jwt
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.core.rate_limit import client_ip
from app.core.security import WrongAudience, decode_access_token
from app.db.base import utcnow
from app.db.session import get_db
from app.models import Admin, AuthSession, User
from app.providers.email import EmailSender
from app.providers.registry import get_email_sender
from app.services.audit import RequestContext
from app.services.auth import AccountKind
from app.services.eligibility import RestrictedAction, ensure_allowed

DbSession = Annotated[Session, Depends(get_db)]
Mailer = Annotated[EmailSender, Depends(get_email_sender)]

# auto_error=False: we raise our own errors so they use the standard error format.
_bearer = HTTPBearer(auto_error=False, description="Access token from sign-in (`Authorization: Bearer <token>`).")


def get_request_context(request: Request) -> RequestContext:
    return RequestContext(
        ip_address=client_ip(request),
        user_agent=request.headers.get("user-agent"),
        request_id=getattr(request.state, "request_id", None),
    )


Ctx = Annotated[RequestContext, Depends(get_request_context)]


def _unauthorized(message: str = "Missing or invalid access token.") -> AppError:
    return AppError("unauthorized", message, status_code=401, headers={"WWW-Authenticate": "Bearer"})


@dataclass
class AuthenticatedUser:
    account: User
    session: AuthSession  # the session this request was made with


@dataclass
class AuthenticatedAdmin:
    account: Admin
    session: AuthSession


def _authenticate(
    db: Session, credentials: HTTPAuthorizationCredentials | None, kind: AccountKind
) -> tuple[User | Admin, AuthSession]:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise _unauthorized()
    try:
        claims = decode_access_token(credentials.credentials, kind.audience)
    except WrongAudience as exc:
        raise AppError("forbidden", "This token can't be used here.", status_code=403) from exc
    except jwt.InvalidTokenError as exc:
        raise _unauthorized() from exc

    session = db.get(AuthSession, claims.session_id)
    owner_id = None if session is None else (session.user_id if kind is AccountKind.USER else session.admin_id)
    if (
        session is None
        or owner_id != claims.subject_id
        or session.revoked_at is not None
        or session.expires_at <= utcnow()
    ):
        raise _unauthorized("Session expired or signed out. Please sign in again.")

    account = db.get(kind.model, claims.subject_id)
    if account is None or not account.is_active:
        raise _unauthorized()
    return account, session


def get_current_user(
    db: DbSession, credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]
) -> AuthenticatedUser:
    account, session = _authenticate(db, credentials, AccountKind.USER)
    assert isinstance(account, User)  # noqa: S101
    if not account.is_email_verified:
        # Tokens are only issued after verification; this is a second line of defence.
        raise AppError("email_not_verified", "Verify your email first.", status_code=403)
    return AuthenticatedUser(account, session)


def get_current_admin(
    db: DbSession, credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]
) -> AuthenticatedAdmin:
    account, session = _authenticate(db, credentials, AccountKind.ADMIN)
    assert isinstance(account, Admin)  # noqa: S101
    return AuthenticatedAdmin(account, session)


CurrentUser = Annotated[AuthenticatedUser, Depends(get_current_user)]
CurrentAdmin = Annotated[AuthenticatedAdmin, Depends(get_current_admin)]


def require_eligible(action: RestrictedAction):  # noqa: ANN201
    """Dependency for endpoints that execute or move money (FR-06).

    Usage (stages 4-7):  `current: Annotated[AuthenticatedUser, Depends(require_eligible(RestrictedAction.RUN_SPLIT))]`
    It runs on the server for every request, so calling the API directly can't skip it.
    """

    def dependency(current: CurrentUser) -> AuthenticatedUser:
        ensure_allowed(current.account, action)
        return current

    return dependency
