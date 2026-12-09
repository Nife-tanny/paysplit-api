"""Money display formatting uses integer maths only."""

import pytest

from app.schemas.common import Money, format_kobo


@pytest.mark.parametrize(
    ("kobo", "expected"),
    [
        (0, "₦0.00"),
        (1, "₦0.01"),
        (99, "₦0.99"),
        (100, "₦1.00"),
        (150_000, "₦1,500.00"),
        (-250, "-₦2.50"),
        (123_456_789_01, "₦123,456,789.01"),
        (9_007_199_254_740_993, "₦90,071,992,547,409.93"),
    ],
)
def test_format_kobo(kobo: int, expected: str) -> None:
    assert format_kobo(kobo, "NGN") == expected


def test_unknown_currency_uses_its_code() -> None:
    assert Money.of(500, "USD").formatted == "USD 5.00"
