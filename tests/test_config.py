from pydantic import SecretStr

from app.core.config import Settings


def test_secrets_are_hidden_when_printed() -> None:
    settings = Settings(paystack_secret_key=SecretStr("sk_test_should_not_print"), environment="test")
    assert "sk_test_should_not_print" not in repr(settings)
    assert "sk_test_should_not_print" not in str(settings.model_dump())
    assert settings.paystack_secret_key is not None
    assert settings.paystack_secret_key.get_secret_value() == "sk_test_should_not_print"


def test_default_timezone_is_lagos() -> None:
    assert Settings(environment="test").timezone == "Africa/Lagos"


def test_production_refuses_to_start_without_jwt_secret() -> None:
    import pytest
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="JWT_SECRET_KEY"):
        Settings(environment="production", jwt_secret_key=None)


def test_email_links_use_render_url_when_no_public_url_is_set() -> None:
    settings = Settings(environment="test", render_external_url="https://paysplit-api.onrender.com/")
    assert settings.base_url == "https://paysplit-api.onrender.com"


def test_empty_jwt_secret_gets_a_random_key_outside_production() -> None:
    settings = Settings(environment="local", jwt_secret_key=SecretStr(""))
    assert settings.jwt_secret_key is not None
    assert len(settings.jwt_secret_key.get_secret_value()) >= 32


def test_production_refuses_a_short_jwt_secret() -> None:
    import pytest
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="JWT_SECRET_KEY"):
        Settings(environment="production", jwt_secret_key=SecretStr("too-short"))


def test_blank_optional_settings_mean_not_set(monkeypatch) -> None:  # noqa: ANN001
    """`FLUTTERWAVE_SECRET_HASH=` (nothing after it) must mean "not configured", never an empty secret."""
    from app.core.config import Settings

    monkeypatch.setenv("FLUTTERWAVE_SECRET_HASH", "")
    monkeypatch.setenv("SANDBOX_TEST_NIN", "  ")
    settings = Settings(environment="test")
    assert settings.flutterwave_secret_hash is None and settings.sandbox_test_nin is None
