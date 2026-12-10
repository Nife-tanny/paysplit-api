"""The smoke test's token reader: code, plain link, tracking link (scripts/smoke_test.py)."""

import httpx
import pytest

from scripts.smoke_test import SmokeFailure, extract_token

TOKEN = "AbC-123_xyz"


def test_the_code_itself_is_used_as_is() -> None:
    assert extract_token(f"  {TOKEN}\n") == TOKEN


def test_a_plain_link_gives_its_token_without_any_request() -> None:
    link = f"https://paysplit.example/v1/auth/verify-email?token={TOKEN}"
    assert extract_token(f"<{link}>") == TOKEN


def test_a_tracking_link_is_followed_but_the_paysplit_page_is_never_opened() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.host == "click.tracker.example":
            return httpx.Response(302, headers={"location": "https://hop.tracker.example/r/2"})
        if request.url.host == "hop.tracker.example":
            final = f"https://paysplit.example/v1/auth/verify-email?token={TOKEN}"
            return httpx.Response(302, headers={"location": final})
        raise AssertionError(f"opened {request.url}: that would use the token")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert extract_token("https://click.tracker.example/c/very-long-id", client) == TOKEN
    assert len(seen) == 2


def test_a_tracking_link_that_never_reveals_the_token_says_paste_the_code() -> None:
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200)))
    with pytest.raises(SmokeFailure, match="CODE"):
        extract_token("https://click.tracker.example/c/abc", client)


def test_the_log_is_utf8_whatever_the_platform_default(tmp_path, monkeypatch) -> None:  # noqa: ANN001
    # Windows opens files as cp1252 by default, which has no "₦": the live smoke run crashed on it.
    from pathlib import Path

    from scripts.smoke_test import Smoke

    real_open = Path.open

    def windows_open(self, mode="r", buffering=-1, encoding=None, *args, **kwargs):  # noqa: ANN001, ANN202
        return real_open(self, mode, buffering, encoding or "cp1252", *args, **kwargs)  # Windows default

    monkeypatch.setattr(Path, "open", windows_open)
    smoke = Smoke(base_url="http://example.invalid", log_path=tmp_path / "smoke.log")
    smoke.say("balances: ₦62,500.00 token=secret-value")
    smoke.log.close()
    assert (tmp_path / "smoke.log").read_text(encoding="utf-8") == "balances: ₦62,500.00 <redacted>\n"


def test_printing_naira_on_a_cp1252_console_does_not_crash(monkeypatch) -> None:  # noqa: ANN001
    import io
    import sys

    from scripts.smoke_test import make_console_safe

    raw = io.BytesIO()
    console = io.TextIOWrapper(raw, encoding="cp1252")  # what a Windows terminal gives Python
    monkeypatch.setattr(sys, "stdout", console)
    make_console_safe()
    print("balance ₦62,500.00")
    console.flush()
    assert raw.getvalue() == b"balance ?62,500.00\r\n" or raw.getvalue() == b"balance ?62,500.00\n"
