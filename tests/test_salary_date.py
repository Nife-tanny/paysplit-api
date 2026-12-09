"""Expected salary date (FR-08): display only, Lagos time, clamped to the month's last day."""

from datetime import UTC, date, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AuditLog
from app.services.salary_date import date_in_month, next_expected_date, today_in_lagos
from tests.helpers import signed_in_user


@pytest.mark.parametrize(
    ("day", "today", "expected"),
    [
        (25, date(2026, 12, 9), date(2026, 12, 25)),  # later this month
        (9, date(2026, 12, 9), date(2026, 12, 9)),  # today counts
        (5, date(2026, 12, 9), date(2027, 1, 5)),  # passed: next month, across the year end
        (31, date(2027, 2, 1), date(2027, 2, 28)),  # February: last day
        (30, date(2028, 2, 10), date(2028, 2, 29)),  # leap year
        (31, date(2026, 4, 15), date(2026, 4, 30)),  # 30-day month
        (31, date(2027, 1, 31), date(2027, 1, 31)),
        (29, date(2027, 1, 30), date(2027, 2, 28)),  # next month is shorter
    ],
)
def test_next_expected_date(day: int, today: date, expected: date) -> None:
    assert next_expected_date(day, today) == expected


def test_date_in_month_clamps() -> None:
    assert date_in_month(2027, 2, 31) == date(2027, 2, 28)
    assert date_in_month(2027, 3, 31) == date(2027, 3, 31)


def test_today_is_lagos_time_not_utc() -> None:
    # 23:30 UTC on Dec 31 is already 00:30 on Jan 1 in Lagos (UTC+1).
    assert today_in_lagos(datetime(2026, 12, 31, 23, 30, tzinfo=UTC)) == date(2027, 1, 1)


def test_get_set_and_audit(api: TestClient, outbox, db: Session) -> None:  # noqa: ANN001
    headers = signed_in_user(api, outbox)  # no KYC: setting the date is configuration
    empty = api.get("/v1/me/salary-date", headers=headers).json()
    assert empty["day_of_month"] is None and empty["next_expected_salary_date"] is None

    body = api.put("/v1/me/salary-date", json={"day_of_month": 31}, headers=headers).json()
    expected = next_expected_date(31, today_in_lagos()).isoformat()
    assert body["day_of_month"] == 31 and body["timezone"] == "Africa/Lagos"
    assert body["next_expected_salary_date"] == body["next_expected_split_date"] == expected
    assert "never splits on this date alone" in body["note"]
    assert api.get("/v1/me/salary-date", headers=headers).json()["day_of_month"] == 31

    api.put("/v1/me/salary-date", json={"day_of_month": 25}, headers=headers)
    log = db.scalars(select(AuditLog).where(AuditLog.action == "salary_date.updated").order_by(AuditLog.created_at))
    assert [entry.details for entry in log] == [{"from": None, "to": 31}, {"from": 31, "to": 25}]


@pytest.mark.parametrize("value", [0, 32, -1, 5.5, "5", None, True])
def test_invalid_days_are_rejected(api: TestClient, outbox, value: object) -> None:  # noqa: ANN001
    headers = signed_in_user(api, outbox)
    assert api.put("/v1/me/salary-date", json={"day_of_month": value}, headers=headers).status_code == 422


def test_salary_date_needs_sign_in(api: TestClient) -> None:
    assert api.get("/v1/me/salary-date").status_code == 401
    assert api.put("/v1/me/salary-date", json={"day_of_month": 5}).status_code == 401
