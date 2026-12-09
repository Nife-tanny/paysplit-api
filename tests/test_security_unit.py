"""Unit tests for the security building blocks (no database needed)."""

import uuid

import jwt
import pytest

from app.core.rate_limit import SlidingWindowLimiter
from app.core.security import (
    Audience,
    WrongAudience,
    create_access_token,
    decode_access_token,
    hash_password,
    hash_token,
    verify_password,
)


def test_password_hash_roundtrip_and_salting() -> None:
    first, second = hash_password("Correct1Horse"), hash_password("Correct1Horse")
    assert first != second  # random salt each time
    assert verify_password("Correct1Horse", first)
    assert not verify_password("correct1horse", first)
    assert not verify_password("anything", "not-a-hash")


def test_access_token_roundtrip_and_audience_separation() -> None:
    user_id, session_id = uuid.uuid4(), uuid.uuid4()
    token, expires_in = create_access_token(user_id, session_id, Audience.USER)
    claims = decode_access_token(token, Audience.USER)
    assert (claims.subject_id, claims.session_id, expires_in) == (user_id, session_id, 900)
    with pytest.raises(WrongAudience):
        decode_access_token(token, Audience.ADMIN)


def test_unsigned_alg_none_tokens_are_rejected() -> None:
    with pytest.raises(jwt.InvalidTokenError):
        decode_access_token(jwt.encode({"sub": "x"}, key=None, algorithm="none"), Audience.USER)


def test_token_hash_is_deterministic_sha256() -> None:
    assert hash_token("abc") == hash_token("abc")
    assert len(hash_token("abc")) == 64


def test_sliding_window_limiter() -> None:
    limiter = SlidingWindowLimiter()
    assert [limiter.hit("k", limit=3, window_seconds=60) for _ in range(3)] == [None, None, None]
    retry_after = limiter.hit("k", limit=3, window_seconds=60)
    assert retry_after is not None and 0 < retry_after <= 60
    assert limiter.hit("other-key", limit=3, window_seconds=60) is None  # keys are independent


def test_client_ip_header_is_used_only_when_configured() -> None:
    from starlette.requests import Request

    from app.core.config import get_settings
    from app.core.rate_limit import client_ip

    scope = {"type": "http", "headers": [(b"cf-connecting-ip", b"203.0.113.9")], "client": ("10.0.0.1", 1234)}
    settings = get_settings()
    assert client_ip(Request(scope)) == "10.0.0.1"
    settings.client_ip_header = "CF-Connecting-IP"
    try:
        assert client_ip(Request(scope)) == "203.0.113.9"
    finally:
        settings.client_ip_header = None
