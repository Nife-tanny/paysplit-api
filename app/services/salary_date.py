"""Expected salary date (FR-08): display only.

The user picks a day of the month (1-31). We show the next date it falls on, in
Lagos time. If the month is shorter (31 in February), the last day of that month
is used.

This date NEVER starts a split. Splits start only when a salary payment is
confirmed by the provider (stage 5 webhook -> stage 6 engine). The expected date
is an estimate for the dashboard and the scheduler's reminders (stage 8).
"""

import calendar
from datetime import date, datetime
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models.user import User
from app.services import audit
from app.services.audit import RequestContext


def date_in_month(year: int, month: int, day: int) -> date:
    """`day` in that month, or the month's last day if the month is shorter (Feb 31 -> Feb 28/29)."""
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(day, last_day))


def next_expected_date(day: int, today: date) -> date:
    """The next date (today included) on which the expected salary day falls."""
    this_month = date_in_month(today.year, today.month, day)
    if this_month >= today:
        return this_month
    year, month = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
    return date_in_month(year, month, day)


def today_in_lagos(now: datetime | None = None) -> date:
    zone = ZoneInfo(get_settings().timezone)
    return (now.astimezone(zone) if now else datetime.now(zone)).date()


def set_expected_day(db: Session, ctx: RequestContext, user: User, day: int) -> User:
    if user.expected_salary_day != day:
        previous = user.expected_salary_day
        user.expected_salary_day = day
        audit.record(
            db,
            ctx,
            "salary_date.updated",
            actor_type="user",
            actor_id=user.id,
            target_type="user",
            target_id=user.id,
            details={"from": previous, "to": day},
        )
        db.commit()
    return user
