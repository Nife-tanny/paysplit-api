"""Passwords, tokens and hashing. Small, well-known building blocks only.

- Passwords: Argon2id (winner of the Password Hashing Competition, OWASP's first
  choice). Slow on purpose, with a random salt per password, so stolen hashes
  are very expensive to crack.
- Access tokens: JWT signed with HMAC-SHA256 (HS256). A JWT is a signed note
  saying "this is user X, session Y, valid until Z". We can check it without a
  database lookup for the signature, but we still check the session row so that
  sign-out works instantly.
- Refresh / email tokens: 32 random bytes from the OS (secrets module). We store
  only their SHA-256 hash. SHA-256 (not Argon2) is fine here because the token is
  long and random: it can't be guessed, so there is nothing to slow down.
"""

import hashlib
import hmac
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from app.core.config import get_settings

_password_hasher = PasswordHasher()  # Argon2id with the library's recommended (RFC 9106) parameters

ISSUER = "paysplit-api"
JWT_ALGORITHM = "HS256"


class Audience(StrEnum):
    """Who a token is for. A customer token can never be used on admin endpoints, and vice versa."""

    USER = "paysplit:user"
    ADMIN = "paysplit:admin"


def hash_password(password: str) -> str:
    return _password_hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return _password_hasher.verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


# Used when the email doesn't exist, so a failed sign-in takes the same time either
# way. Otherwise an attacker could tell "no such account" from "wrong password" by timing.
_DUMMY_HASH = _password_hasher.hash(secrets.token_urlsafe(16))


def spend_password_check_time(password: str) -> None:
    verify_password(password, _DUMMY_HASH)


def new_random_token() -> str:
    """URL-safe random token (43 characters, 256 bits of randomness)."""
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def tokens_equal(a: str, b: str) -> bool:
    """Constant-time comparison (doesn't leak how many characters matched)."""
    return hmac.compare_digest(a, b)


@dataclass(frozen=True)
class AccessClaims:
    subject_id: uuid.UUID
    session_id: uuid.UUID
    audience: Audience


def create_access_token(subject_id: uuid.UUID, session_id: uuid.UUID, audience: Audience) -> tuple[str, int]:
    """Returns (token, seconds until it expires)."""
    settings = get_settings()
    lifetime = timedelta(minutes=settings.access_token_minutes)
    now = datetime.now(UTC)
    claims = {
        "iss": ISSUER,
        "aud": audience.value,
        "sub": str(subject_id),
        "sid": str(session_id),
        "typ": "access",
        "iat": now,
        "exp": now + lifetime,
        "jti": uuid.uuid4().hex,
    }
    assert settings.jwt_secret_key is not None  # set by Settings validation  # noqa: S101
    token = jwt.encode(claims, settings.jwt_secret_key.get_secret_value(), algorithm=JWT_ALGORITHM)
    return token, int(lifetime.total_seconds())


class WrongAudience(Exception):
    """A valid token, but for the other side of the API (customer vs admin)."""


def decode_access_token(token: str, audience: Audience) -> AccessClaims:
    """Raises jwt.InvalidTokenError (bad/expired/tampered) or WrongAudience."""
    settings = get_settings()
    assert settings.jwt_secret_key is not None  # noqa: S101
    try:
        claims = jwt.decode(
            token,
            settings.jwt_secret_key.get_secret_value(),
            # Only HS256 is accepted. This blocks the classic "alg: none" attack.
            algorithms=[JWT_ALGORITHM],
            audience=audience.value,
            issuer=ISSUER,
            options={"require": ["exp", "iat", "sub", "sid", "aud", "iss"]},
        )
    except jwt.InvalidAudienceError as exc:
        raise WrongAudience from exc
    if claims.get("typ") != "access":
        raise jwt.InvalidTokenError("not an access token")
    try:
        return AccessClaims(uuid.UUID(claims["sub"]), uuid.UUID(claims["sid"]), audience)
    except ValueError as exc:
        raise jwt.InvalidTokenError("malformed subject") from exc
