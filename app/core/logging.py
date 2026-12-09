"""Structured (JSON) logging with automatic redaction of sensitive fields.

Structured logs are key=value records instead of free text, so a log search
can filter on fields like request_id or path.

The redaction step runs on EVERY log record before it is written. Any field
whose name looks sensitive (password, token, bvn, account_number, ...) is
replaced with '[REDACTED]'. This is a safety net: we still avoid logging PII
in the first place, but if someone forgets, the secret never reaches the log.
"""

import logging
import re
import sys
from collections.abc import MutableMapping
from typing import Any

import structlog

# A key is sensitive if it CONTAINS one of these (e.g. "new_password", "access_token").
SENSITIVE_SUBSTRINGS: tuple[str, ...] = (
    "password",
    "secret",
    "token",
    "authorization",
    "api_key",
    "apikey",
    "account_number",
    "database_url",
    # The Fixie proxy URL holds a password (stage 7).
    "fixie",
    "proxy_url",
    # Personal data: we log ids, never the email address or phone number itself.
    "email",
    "phone",
)
# Short words are matched as whole words only, so "nin" hides "nin" and "user_nin"
# but not "warning" or "running".
SENSITIVE_WORDS: frozenset[str] = frozenset({"bvn", "nin", "pin", "otp", "cvv", "card", "dsn"})
REDACTED = "[REDACTED]"
# "scheme://user:password@host" anywhere inside a text value (e.g. a proxy or database URL in an
# error message): the user:password part is replaced, the rest is kept for debugging.
_URL_CREDENTIALS = re.compile(r"([a-z][a-z0-9+.-]*://)[^\s/@:]+:[^\s/@]+@", re.IGNORECASE)


def _is_sensitive(key: str) -> bool:
    lowered = key.lower()
    if any(marker in lowered for marker in SENSITIVE_SUBSTRINGS):
        return True
    words = re.split(r"[^a-z0-9]+", lowered)
    return any(word in SENSITIVE_WORDS for word in words)


def _redact(value: Any) -> Any:
    """Walk dicts and lists so nested sensitive fields are also hidden."""
    if isinstance(value, dict):
        return {k: (REDACTED if _is_sensitive(str(k)) else _redact(v)) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_redact(v) for v in value]
    if isinstance(value, str) and "@" in value:
        return _URL_CREDENTIALS.sub(rf"\1{REDACTED}@", value)
    return value


def redact_sensitive_fields(
    _logger: Any, _method_name: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """structlog processor: hide sensitive keys anywhere in the log record."""
    for key in list(event_dict.keys()):
        if key == "event":
            continue
        event_dict[key] = REDACTED if _is_sensitive(key) else _redact(event_dict[key])
    if isinstance(event_dict.get("event"), str):
        event_dict["event"] = _redact(event_dict["event"])
    return event_dict


def configure_logging(level: str = "INFO") -> None:
    """Set up JSON logs on stdout (Render collects stdout as the service log)."""
    logging.basicConfig(format="%(message)s", stream=sys.stdout, level=level.upper())
    # httpx logs every outgoing request URL at INFO. Those URLs can hold personal data
    # (e.g. an account-lookup query string carries the account number), and they bypass
    # the redaction below because they are plain text, so only warnings are let through.
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,  # adds request_id set by middleware
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            redact_sensitive_fields,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(logging.getLevelName(level.upper())),
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=True,
    )


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    return structlog.get_logger(name)
