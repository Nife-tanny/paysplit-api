"""Shapes shared by many endpoints: money and paginated lists."""

from typing import Annotated

from fastapi import Query
from pydantic import BaseModel, Field

CURRENCY_SYMBOLS = {"NGN": "₦"}


def format_kobo(amount_kobo: int, currency: str) -> str:
    """150000 -> '₦1,500.00'. Integer arithmetic only (divmod), so no float rounding can creep in."""
    sign = "-" if amount_kobo < 0 else ""
    major, minor = divmod(abs(amount_kobo), 100)
    symbol = CURRENCY_SYMBOLS.get(currency, currency + " ")
    return f"{sign}{symbol}{major:,}.{minor:02d}"


class Money(BaseModel):
    """Every amount in the API looks like this. `amount_kobo` is the value to compute with."""

    amount_kobo: int = Field(description="Whole number of kobo (1 NGN = 100 kobo). Never a float.")
    currency: str = Field(description="ISO 4217 code. Only NGN is supported today.", examples=["NGN"])
    formatted: str = Field(description="For display only, e.g. ₦1,500.00. Don't parse it.", examples=["₦1,500.00"])

    @classmethod
    def of(cls, amount_kobo: int, currency: str) -> "Money":
        return cls(amount_kobo=amount_kobo, currency=currency, formatted=format_kobo(amount_kobo, currency))


class Pagination(BaseModel):
    limit: int
    offset: int
    total: int = Field(description="Number of items matching the filters, across all pages.")


class PageParams(BaseModel):
    limit: int
    offset: int


def page_params(
    limit: Annotated[int, Query(ge=1, le=100, description="Items per page (1-100).")] = 20,
    offset: Annotated[int, Query(ge=0, le=100_000, description="Items to skip.")] = 0,
) -> PageParams:
    """FastAPI dependency so every list endpoint uses the same `limit` / `offset` rules."""
    return PageParams(limit=limit, offset=offset)
