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
