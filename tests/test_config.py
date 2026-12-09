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
