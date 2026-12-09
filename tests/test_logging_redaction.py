from app.core.logging import REDACTED, redact_sensitive_fields


def _redact(record: dict) -> dict:
    return dict(redact_sensitive_fields(None, "info", dict(record)))


def test_sensitive_top_level_fields_are_redacted() -> None:
    out = _redact({"event": "login", "password": "p", "access_token": "t", "bvn": "22222222222", "user_id": 7})
    assert out["password"] == REDACTED
    assert out["access_token"] == REDACTED
    assert out["bvn"] == REDACTED
    assert out["user_id"] == 7
    assert out["event"] == "login"


def test_nested_sensitive_fields_are_redacted() -> None:
    out = _redact({"event": "x", "payload": {"account_number": "0123456789", "items": [{"nin": "1"}], "bank": "058"}})
    assert out["payload"]["account_number"] == REDACTED
    assert out["payload"]["items"][0]["nin"] == REDACTED
    assert out["payload"]["bank"] == "058"


def test_short_words_do_not_cause_false_positives() -> None:
    out = _redact({"event": "x", "warning": "w", "running_total": 5, "shipping": "s"})
    assert out == {"event": "x", "warning": "w", "running_total": 5, "shipping": "s"}


def test_access_log_never_contains_query_string_tokens(api, outbox, capsys) -> None:  # noqa: ANN001
    from tests.helpers import signup_body, verification_token

    api.post("/v1/auth/signup", json=signup_body())
    token = verification_token(outbox)
    capsys.readouterr()
    api.get("/v1/auth/verify-email", params={"token": token})
    logs = capsys.readouterr().out
    assert '"path": "/v1/auth/verify-email"' in logs
    assert token not in logs
    assert "ada@example.com" not in logs


def test_email_and_phone_fields_are_redacted() -> None:
    out = _redact({"event": "x", "email": "a@b.com", "to_email": "a@b.com", "phone": "080"})
    assert out["email"] == out["to_email"] == out["phone"] == REDACTED


def test_outgoing_http_request_urls_are_not_logged() -> None:
    """httpx would log full URLs (an account lookup URL holds the account number) at INFO."""
    import logging

    from app.core.logging import configure_logging

    configure_logging("INFO")
    assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)
    assert not logging.getLogger("httpcore").isEnabledFor(logging.INFO)


def test_proxy_credentials_are_redacted_anywhere() -> None:
    """Stage 7: FIXIE_URL holds a password. Even if it slips into a message, the password is hidden."""
    url = "http://fixie:s3cr3t@velodrome.usefixie.com:80"
    out = _redact({"event": f"proxy failed {url}", "reason": f"ProxyError {url}", "fixie_url": url})
    assert out["fixie_url"] == REDACTED
    assert "s3cr3t" not in out["event"] and "s3cr3t" not in out["reason"]
    assert "velodrome.usefixie.com" in out["reason"]  # the host stays, for debugging
    assert _redact({"event": "x", "note": "write to a@b.com"})["note"] == "write to a@b.com"
