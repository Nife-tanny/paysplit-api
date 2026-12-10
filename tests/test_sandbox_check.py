"""scripts/sandbox_check.py: loading .env by itself, and the duplicate-reference check that can't pass by accident."""

import importlib.util
import os
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "sandbox_check.py"


def load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("sandbox_check", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sandbox_check = load_script()


# --- .env loading -------------------------------------------------------------------------------


def test_env_file_is_loaded_into_the_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PAYSPLIT_CHECK_ONLY_IN_DOTENV", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text("PAYSPLIT_CHECK_ONLY_IN_DOTENV=from-dotenv\n# a comment\n")
    assert sandbox_check.load_env_file(env_file) is True
    assert os.environ["PAYSPLIT_CHECK_ONLY_IN_DOTENV"] == "from-dotenv"
    monkeypatch.delenv("PAYSPLIT_CHECK_ONLY_IN_DOTENV")  # don't leak into other tests


def test_a_variable_already_set_in_the_shell_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAYSPLIT_CHECK_BOTH", "from-shell")
    env_file = tmp_path / ".env"
    env_file.write_text("PAYSPLIT_CHECK_BOTH=from-dotenv\n")
    sandbox_check.load_env_file(env_file)
    assert os.environ["PAYSPLIT_CHECK_BOTH"] == "from-shell"


def test_no_env_file_is_fine(tmp_path: Path) -> None:
    assert sandbox_check.load_env_file(tmp_path / "missing.env") is False


def test_the_default_path_is_the_repo_root_env() -> None:
    assert sandbox_check.REPO_ROOT / ".env" == SCRIPT.parent.parent / ".env"


# --- The duplicate-reference check ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("first_accepted", "code", "message", "expected"),
    [
        # The Dec 9 false pass: the account can't send transfers at all. Must FAIL now.
        (False, 400, "merchant is not enabled to make transfers.", False),
        (True, 400, "merchant is not enabled to make transfers.", False),
        (True, 400, "Please enable IP Whitelisting to access this service", False),
        (True, 200, "Transfer Queued Successfully", False),  # accepted twice: no protection shown
        (True, 400, "Duplicate reference", True),
        (True, 400, "Transfer with this reference already exists", True),
        (False, 400, "Duplicate reference", False),  # the first one failed: nothing to be a duplicate of
    ],
)
def test_duplicate_check_passes_only_on_a_real_duplicate_refusal(
    first_accepted: bool, code: int, message: str, expected: bool
) -> None:
    ok, detail = sandbox_check.duplicate_reference_verdict(first_accepted, code, message)
    assert ok is expected
    assert detail  # always says why


def test_v4_check_refuses_to_run_without_keys_or_outside_the_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FLUTTERWAVE_V4_CLIENT_ID", raising=False)
    [result] = sandbox_check.flutterwave_v4_checks()
    assert result["ok"] is False and "missing" in result["detail"]
    monkeypatch.setenv("FLUTTERWAVE_V4_CLIENT_ID", "id")
    monkeypatch.setenv("FLUTTERWAVE_V4_CLIENT_SECRET", "secret")
    monkeypatch.setenv("FLUTTERWAVE_V4_BASE_URL", "https://f4bexperience.flutterwave.com")
    [result] = sandbox_check.flutterwave_v4_checks()
    assert result["ok"] is False and "not the sandbox" in result["detail"]
