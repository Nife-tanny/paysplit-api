"""Authentication logic: sign up, email verification, sign in, sessions, passwords.

This module knows nothing about HTTP. Endpoints call these functions, which
change the database (in ONE transaction, together with the audit entry) and
return the emails to send. The endpoint sends them after the response.

Customers and admins share this logic. AccountKind describes the differences
(which table, which token audience, how long a session lasts).

Security choices you will see below:
- Answers never reveal whether an email has an account (sign-up, resend,
  forgot password all answer the same way). Sign-in says only "invalid email or
  password" for both cases, and takes the same time for both.
- Rows are locked (SELECT ... FOR UPDATE) when two requests could race, e.g.
  two refreshes with the same token or two wrong passwords at the same moment.
- Per-account email limits are counted in the database, so they survive restarts.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.security import (
    Audience,
    create_access_token,
    hash_password,
    hash_token,
    new_random_token,
    spend_password_check_time,
    verify_password,
)
from app.models import Admin, AuthSession, OneTimeToken, TokenPurpose, User
from app.providers.email import EmailMessage
from app.services import audit, emails, notifications
from app.services.audit import RequestContext

# At most this many verification or reset emails per account per hour (abuse + cost protection).
MAX_EMAILS_PER_ACCOUNT_PER_HOUR = 3

Account = User | Admin


class AccountKind(StrEnum):
    USER = "user"
    ADMIN = "admin"

    @property
    def model(self) -> type[Account]:
        return User if self is AccountKind.USER else Admin

    @property
    def audience(self) -> Audience:
        return Audience.USER if self is AccountKind.USER else Audience.ADMIN

    @property
    def session_lifetime(self) -> timedelta:
        settings = get_settings()
        if self is AccountKind.USER:
            return timedelta(days=settings.user_session_days)
        return timedelta(hours=settings.admin_session_hours)


def kind_of(account: Account) -> AccountKind:
    return AccountKind.USER if isinstance(account, User) else AccountKind.ADMIN


def _owner_filter(model: type[AuthSession] | type[OneTimeToken], account: Account):  # noqa: ANN202
    """`user_id = X` for customers, `admin_id = X` for admins."""
    column = model.user_id if isinstance(account, User) else model.admin_id
    return column == account.id


def _owner_fields(account: Account) -> dict[str, uuid.UUID]:
    return {"user_id": account.id} if isinstance(account, User) else {"admin_id": account.id}


def _now() -> datetime:
    return datetime.now(UTC)


def normalize_email(email: str) -> str:
    return email.strip().lower()


@dataclass(frozen=True)
class TokenPair:
    access_token: str
    expires_in: int
    refresh_token: str
    refresh_token_expires_at: datetime
    session_id: uuid.UUID


INVALID_TOKEN = AppError("invalid_token", "This link or code is invalid or has expired.", status_code=400)
INVALID_CREDENTIALS = AppError("invalid_credentials", "Invalid email or password.", status_code=401)
INVALID_REFRESH = AppError(
    "invalid_refresh_token", "Session expired or signed out. Please sign in again.", status_code=401
)


# ---------------------------------------------------------------- one-time tokens


def _issue_token(db: Session, account: Account, purpose: TokenPurpose, lifetime: timedelta) -> str:
    token = new_random_token()
    db.add(
        OneTimeToken(
            **_owner_fields(account),
            purpose=purpose.value,
            token_hash=hash_token(token),
            expires_at=_now() + lifetime,
        )
    )
    return token


def _emails_sent_last_hour(db: Session, account: Account, purpose: TokenPurpose) -> int:
    since = _now() - timedelta(hours=1)
    return (
        db.scalar(
            select(func.count())
            .select_from(OneTimeToken)
            .where(_owner_filter(OneTimeToken, account), OneTimeToken.purpose == purpose.value)
            .where(OneTimeToken.created_at >= since)
        )
        or 0
    )


def _already_verified_by(db: Session, token: str) -> User | None:
    """The user, if this is the unexpired token that ALREADY verified them (a repeat of the same link).

    Other links that were cancelled when the email got verified still answer "invalid".
    """
    row = db.scalar(
        select(OneTimeToken).where(
            OneTimeToken.token_hash == hash_token(token),
            OneTimeToken.purpose == TokenPurpose.EMAIL_VERIFICATION.value,
        )
    )
    if row is None or row.used_at is None or row.expires_at <= _now() or row.user_id is None:
        return None
    user = db.get(User, row.user_id)
    if user is None or user.email_verified_at is None or user.email_verified_at != row.used_at:
        return None
    return user


def _consume_token(db: Session, token: str, purpose: TokenPurpose) -> OneTimeToken:
    """Find a valid token, lock it, mark it used. Raises INVALID_TOKEN otherwise."""
    row = db.scalar(
        select(OneTimeToken)
        .where(OneTimeToken.token_hash == hash_token(token), OneTimeToken.purpose == purpose.value)
        .with_for_update()  # two clicks at once: the second waits, then sees used_at and fails
    )
    if row is None or row.used_at is not None or row.expires_at <= _now():
        raise INVALID_TOKEN
    row.used_at = _now()
    return row


def _invalidate_tokens(db: Session, account: Account, purpose: TokenPurpose) -> None:
    """Old links stop working once one has been used (or the password changed)."""
    db.execute(
        update(OneTimeToken)
        .where(_owner_filter(OneTimeToken, account), OneTimeToken.purpose == purpose.value)
        .where(OneTimeToken.used_at.is_(None))
        .values(used_at=_now())
    )


def _verification_message(account: User, token: str) -> EmailMessage:
    settings = get_settings()
    link = f"{settings.base_url}/v1/auth/verify-email?token={token}"
    return emails.verification_email(
        account.email, account.first_name, link, settings.email_verification_hours, code=token
    )


def _new_verification_email(db: Session, user: User) -> list[EmailMessage]:
    if _emails_sent_last_hour(db, user, TokenPurpose.EMAIL_VERIFICATION) >= MAX_EMAILS_PER_ACCOUNT_PER_HOUR:
        return []  # quietly skip: the caller's answer doesn't change, so this reveals nothing
    hours = get_settings().email_verification_hours
    token = _issue_token(db, user, TokenPurpose.EMAIL_VERIFICATION, timedelta(hours=hours))
    return [_verification_message(user, token)]


# ---------------------------------------------------------------- sign up + email verification


def sign_up(
    db: Session, ctx: RequestContext, *, email: str, password: str, first_name: str, last_name: str
) -> list[EmailMessage]:
    """FR-01. Creates the account (unverified) and returns the verification email.

    A duplicate email gets the SAME answer (the endpoint always says "check your
    email"), so sign-up can't be used to discover who has an account. The real
    owner gets an email telling them about the attempt instead.
    """
    email = normalize_email(email)
    # Hash first, in every case, so a duplicate doesn't answer faster than a new sign-up.
    password_hash = hash_password(password)

    existing = db.scalar(select(User).where(User.email == email))
    if existing is not None:
        return _handle_duplicate_sign_up(db, ctx, existing)

    user = User(email=email, first_name=first_name, last_name=last_name, password_hash=password_hash)
    db.add(user)
    try:
        db.flush()  # sends the INSERT now so a duplicate is caught here, before anything else
    except IntegrityError:
        # Two sign-ups with the same email at the same moment: the unique index let only one in.
        db.rollback()
        existing = db.scalar(select(User).where(User.email == email))
        return _handle_duplicate_sign_up(db, ctx, existing) if existing else []

    messages = _new_verification_email(db, user)
    audit.record(db, ctx, "user.signed_up", actor_type="user", actor_id=user.id, target_type="user", target_id=user.id)
    db.commit()
    return messages


def _handle_duplicate_sign_up(db: Session, ctx: RequestContext, user: User) -> list[EmailMessage]:
    if user.is_email_verified:
        messages = [emails.account_exists_email(user.email, user.first_name)]
    else:
        messages = _new_verification_email(db, user)  # they probably lost the first email
    audit.record(db, ctx, "user.sign_up_duplicate", actor_type="user", target_type="user", target_id=user.id)
    db.commit()
    return messages


def verify_email(db: Session, ctx: RequestContext, token: str) -> User:
    """Mark the email verified. Repeating it with the same (unexpired) link is a harmless success.

    Why repeats succeed: opening the link in a browser uses the token, and so can an email
    security scanner that "clicks" links before the person does. If the account is already
    verified, a second use of a genuine, unexpired verification token changes nothing, so it
    answers "verified" instead of a confusing "invalid link". Password-reset tokens stay strictly
    single-use (they change something every time).
    """
    already = _already_verified_by(db, token)
    if already is not None:
        return already
    row = _consume_token(db, token, TokenPurpose.EMAIL_VERIFICATION)
    user = db.get(User, row.user_id)
    if user is None:
        raise INVALID_TOKEN
    if user.email_verified_at is None:
        # Same instant as the token's used_at: that's how a repeat of THIS link is recognised later.
        user.email_verified_at = row.used_at
    _invalidate_tokens(db, user, TokenPurpose.EMAIL_VERIFICATION)
    audit.record(
        db, ctx, "user.email_verified", actor_type="user", actor_id=user.id, target_type="user", target_id=user.id
    )
    db.commit()
    return user


def resend_verification(db: Session, ctx: RequestContext, email: str) -> list[EmailMessage]:
    user = db.scalar(select(User).where(User.email == normalize_email(email)))
    if user is None or user.is_email_verified or not user.is_active:
        return []
    messages = _new_verification_email(db, user)
    if messages:
        audit.record(db, ctx, "user.verification_resent", actor_type="user", target_type="user", target_id=user.id)
    db.commit()
    return messages


# ---------------------------------------------------------------- sign in + sessions


def sign_in(db: Session, ctx: RequestContext, kind: AccountKind, *, email: str, password: str) -> TokenPair:
    settings = get_settings()
    model = kind.model
    # FOR UPDATE: two wrong passwords at the same moment must both be counted.
    account = db.scalar(select(model).where(model.email == normalize_email(email)).with_for_update())

    if account is None:
        spend_password_check_time(password)
        audit.record(db, ctx, f"{kind}.login_failed", actor_type=kind.value, details={"reason": "unknown_account"})
        db.commit()
        raise INVALID_CREDENTIALS

    now = _now()
    if account.locked_until is not None and account.locked_until > now:
        db.rollback()
        minutes = max(1, int((account.locked_until - now).total_seconds() // 60) + 1)
        raise AppError(
            "account_locked",
            f"Too many failed sign-in attempts. Try again in {minutes} minute(s), or reset your password.",
            status_code=429,
            headers={"Retry-After": str(int((account.locked_until - now).total_seconds()) + 1)},
        )

    if not verify_password(password, account.password_hash):
        account.failed_login_count += 1
        details: dict[str, object] = {"reason": "wrong_password", "failed_count": account.failed_login_count}
        if account.failed_login_count >= settings.max_failed_logins:
            account.locked_until = now + timedelta(minutes=settings.lockout_minutes)
            account.failed_login_count = 0
            audit.record(
                db, ctx, f"{kind}.account_locked", actor_type="system", target_type=kind.value, target_id=account.id
            )
        audit.record(db, ctx, f"{kind}.login_failed", actor_type=kind.value, actor_id=account.id, details=details)
        db.commit()
        raise INVALID_CREDENTIALS

    # The password is right. These checks come AFTER it, so they reveal nothing to a guesser.
    if not account.is_active:
        db.rollback()
        raise AppError("account_disabled", "This account is disabled. Contact support.", status_code=403)
    if isinstance(account, User) and not account.is_email_verified:
        db.rollback()
        raise AppError(
            "email_not_verified",
            "Verify your email before signing in. Check your inbox (and spam), or ask for a new link.",
            status_code=403,
        )

    account.failed_login_count = 0
    account.locked_until = None
    account.last_login_at = now
    new_device = isinstance(account, User) and _is_new_device(db, account.id, ctx)
    pair = _create_session(db, ctx, account, kind)
    if new_device:
        _new_login_alert(db, ctx, account, pair.session_id, now)
    audit.record(
        db,
        ctx,
        f"{kind}.login_succeeded",
        actor_type=kind.value,
        actor_id=account.id,
        target_type="session",
        target_id=pair.session_id,
    )
    db.commit()
    return pair


NEW_DEVICE_LOOKBACK = timedelta(days=90)


def _is_new_device(db: Session, user_id: uuid.UUID, ctx: RequestContext) -> bool:
    """A sign-in is "new" when no session in the last 90 days came from the same browser/app
    (user agent) AND the same IP address. The very first sign-in after sign-up is not alerted:
    there is nothing to compare it with, and the user just created the account.
    Checking both means a thief using a stolen password from another network is always alerted;
    the cost is an extra alert when the user's own phone changes network."""
    since = _now() - NEW_DEVICE_LOOKBACK
    sessions = db.execute(
        select(AuthSession.ip_address, AuthSession.user_agent).where(
            AuthSession.user_id == user_id, AuthSession.created_at >= since
        )
    ).all()
    if not sessions:
        return False
    agent = (ctx.user_agent or "")[:255] or None
    return all(not (ip == ctx.ip_address and ua == agent) for ip, ua in sessions)


def _masked_ip(ip: str | None) -> str:
    if not ip:
        return "an unknown address"
    if ":" in ip:  # IPv6: keep the first two groups
        return ":".join(ip.split(":")[:2]) + ":…"
    parts = ip.split(".")
    return ".".join(parts[:2] + ["x", "x"]) if len(parts) == 4 else "an unknown address"


def _new_login_alert(db: Session, ctx: RequestContext, user: User, session_id: uuid.UUID, now: datetime) -> None:
    """Mandatory security notice (Scope: "new-login/security alerts"). Always emailed."""
    device = (ctx.user_agent or "an unknown device")[:80]
    when = now.astimezone(ZoneInfo(get_settings().timezone)).strftime("%a %d %b %Y, %H:%M")
    notifications.notify_safely(
        db,
        user_id=user.id,
        kind="new_login",
        title="New sign-in to your PaySplit account",
        body=(
            f"Your account was signed in to on {when} (Lagos time) from {device}, "
            f"network address {_masked_ip(ctx.ip_address)}.\n"
            "If this was you, you don't need to do anything.\n"
            "If it wasn't you, change your password now: that signs out every other device. "
            "You can also see and end sessions under GET /v1/auth/sessions."
        ),
        dedupe_key=f"new_login:{session_id}",
        data={"session_id": str(session_id), "signed_in_at": now.isoformat()},
    )


def _create_session(db: Session, ctx: RequestContext, account: Account, kind: AccountKind) -> TokenPair:
    refresh_token = new_random_token()
    session = AuthSession(
        id=uuid.uuid4(),
        **_owner_fields(account),
        refresh_token_hash=hash_token(refresh_token),
        expires_at=_now() + kind.session_lifetime,
        last_used_at=_now(),
        ip_address=ctx.ip_address,
        user_agent=(ctx.user_agent or "")[:255] or None,
    )
    db.add(session)
    access_token, expires_in = create_access_token(account.id, session.id, kind.audience)
    return TokenPair(access_token, expires_in, refresh_token, session.expires_at, session.id)


def refresh_session(db: Session, ctx: RequestContext, kind: AccountKind, refresh_token: str) -> TokenPair:
    """Swap a refresh token for a new access token AND a new refresh token (rotation)."""
    token_hash = hash_token(refresh_token)
    session = db.scalar(select(AuthSession).where(AuthSession.refresh_token_hash == token_hash).with_for_update())

    if session is None:
        # Is it a refresh token we ALREADY replaced? Then two parties hold it: the user
        # and someone who copied it. We can't tell which is which, so end the session.
        stolen = db.scalar(
            select(AuthSession).where(AuthSession.previous_refresh_token_hash == token_hash).with_for_update()
        )
        if stolen is not None and stolen.revoked_at is None:
            stolen.revoked_at = _now()
            stolen.revoked_reason = "refresh_token_reuse"
            owner_kind = AccountKind.USER if stolen.user_id else AccountKind.ADMIN
            audit.record(
                db,
                ctx,
                "auth.refresh_token_reuse_detected",
                actor_type="system",
                target_type="session",
                target_id=stolen.id,
                details={"owner_type": owner_kind.value, "owner_id": str(stolen.principal_id)},
            )
            db.commit()
        raise INVALID_REFRESH

    owned_by_kind = (session.user_id is not None) == (kind is AccountKind.USER)
    if not owned_by_kind or session.revoked_at is not None or session.expires_at <= _now():
        db.rollback()
        raise INVALID_REFRESH

    account = db.get(kind.model, session.principal_id)
    if account is None or not account.is_active:
        db.rollback()
        raise INVALID_REFRESH

    new_refresh = new_random_token()
    session.previous_refresh_token_hash = token_hash
    session.refresh_token_hash = hash_token(new_refresh)
    session.last_used_at = _now()
    access_token, expires_in = create_access_token(account.id, session.id, kind.audience)
    db.commit()
    return TokenPair(access_token, expires_in, new_refresh, session.expires_at, session.id)


def revoke_session(db: Session, ctx: RequestContext, account: Account, session: AuthSession, reason: str) -> None:
    if session.revoked_at is None:
        session.revoked_at = _now()
        session.revoked_reason = reason
        kind = kind_of(account)
        audit.record(
            db,
            ctx,
            f"{kind}.session_revoked",
            actor_type=kind.value,
            actor_id=account.id,
            target_type="session",
            target_id=session.id,
            details={"reason": reason},
        )
    db.commit()


def list_active_sessions(db: Session, account: Account) -> list[AuthSession]:
    return list(
        db.scalars(
            select(AuthSession)
            .where(_owner_filter(AuthSession, account))
            .where(AuthSession.revoked_at.is_(None), AuthSession.expires_at > _now())
            .order_by(AuthSession.created_at.desc())
        )
    )


def get_own_session(db: Session, account: Account, session_id: uuid.UUID) -> AuthSession:
    """404 (not 403) for someone else's session: don't even confirm that it exists."""
    session = db.scalar(select(AuthSession).where(AuthSession.id == session_id, _owner_filter(AuthSession, account)))
    if session is None:
        raise AppError("not_found", "Session not found.", status_code=404)
    return session


def _revoke_all_sessions(db: Session, account: Account, reason: str, keep: uuid.UUID | None = None) -> None:
    stmt = (
        update(AuthSession)
        .where(_owner_filter(AuthSession, account), AuthSession.revoked_at.is_(None))
        .values(revoked_at=_now(), revoked_reason=reason)
    )
    if keep is not None:
        stmt = stmt.where(AuthSession.id != keep)
    db.execute(stmt)


# ---------------------------------------------------------------- passwords


def forgot_password(db: Session, ctx: RequestContext, kind: AccountKind, email: str) -> list[EmailMessage]:
    model = kind.model
    account = db.scalar(select(model).where(model.email == normalize_email(email)))
    if account is None or not account.is_active:
        return []
    if _emails_sent_last_hour(db, account, TokenPurpose.PASSWORD_RESET) >= MAX_EMAILS_PER_ACCOUNT_PER_HOUR:
        return []
    minutes = get_settings().password_reset_minutes
    token = _issue_token(db, account, TokenPurpose.PASSWORD_RESET, timedelta(minutes=minutes))
    audit.record(
        db, ctx, f"{kind}.password_reset_requested", actor_type=kind.value, target_type=kind.value, target_id=account.id
    )
    db.commit()
    return [emails.password_reset_email(account.email, account.first_name, token, minutes)]


def reset_password(
    db: Session, ctx: RequestContext, kind: AccountKind, *, token: str, new_password: str
) -> list[EmailMessage]:
    row = _consume_token(db, token, TokenPurpose.PASSWORD_RESET)
    owner_id = row.user_id if kind is AccountKind.USER else row.admin_id
    account = db.get(kind.model, owner_id) if owner_id else None
    if account is None:
        # e.g. an admin reset code sent to the customer endpoint
        db.rollback()
        raise INVALID_TOKEN
    _set_password(account, new_password)
    _invalidate_tokens(db, account, TokenPurpose.PASSWORD_RESET)
    # Whoever knew the old password may still be signed in somewhere: sign out everywhere.
    _revoke_all_sessions(db, account, reason="password_reset")
    audit.record(
        db,
        ctx,
        f"{kind}.password_reset_completed",
        actor_type=kind.value,
        actor_id=account.id,
        target_type=kind.value,
        target_id=account.id,
    )
    db.commit()
    return [emails.password_changed_email(account.email, account.first_name)]


def change_password(
    db: Session,
    ctx: RequestContext,
    account: Account,
    current_session: AuthSession,
    *,
    current_password: str,
    new_password: str,
) -> list[EmailMessage]:
    """Signed-in password change. Asks for the current password again (a stolen
    access token alone must not be enough to take over the account)."""
    kind = kind_of(account)
    if not verify_password(current_password, account.password_hash):
        audit.record(db, ctx, f"{kind}.password_change_failed", actor_type=kind.value, actor_id=account.id)
        db.commit()
        raise AppError("wrong_current_password", "Current password is incorrect.", status_code=400)
    _set_password(account, new_password)
    _revoke_all_sessions(db, account, reason="password_changed", keep=current_session.id)
    audit.record(
        db,
        ctx,
        f"{kind}.password_changed",
        actor_type=kind.value,
        actor_id=account.id,
        target_type=kind.value,
        target_id=account.id,
    )
    db.commit()
    return [emails.password_changed_email(account.email, account.first_name)]


def _set_password(account: Account, new_password: str) -> None:
    account.password_hash = hash_password(new_password)
    account.password_changed_at = _now()
    account.failed_login_count = 0
    account.locked_until = None


# ---------------------------------------------------------------- admins (CLI only)


def create_admin(
    db: Session, *, email: str, password: str, first_name: str, last_name: str, phone: str | None = None
) -> Admin:
    """Used ONLY by scripts/create_admin.py. There is no HTTP endpoint that creates admins."""
    admin = Admin(
        email=normalize_email(email),
        first_name=first_name,
        last_name=last_name,
        phone=phone,
        password_hash=hash_password(password),
    )
    db.add(admin)
    db.flush()
    audit.record(
        db,
        audit.SYSTEM_CONTEXT,
        "admin.created",
        actor_type="system",
        target_type="admin",
        target_id=admin.id,
        details={"via": "cli"},
    )
    db.commit()
    return admin
