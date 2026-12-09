"""In-app notifications and the monthly summary (stage 8; stage 11 adds email and preferences)."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.api.auth import E401, E403
from app.api.deps import CurrentUser, DbSession
from app.core.errors import ErrorResponse
from app.db.base import utcnow
from app.schemas.common import PageParams, Pagination, page_params
from app.schemas.notifications import (
    MarkAllReadResponse,
    MonthlySummaryResponse,
    NotificationListResponse,
    NotificationResponse,
)
from app.services import notifications, summaries
from app.services.salary_date import today_in_lagos

router = APIRouter(prefix="/v1/notifications", tags=["Notifications"])
summary_router = APIRouter(prefix="/v1/me", tags=["Me"])

Page = Annotated[PageParams, Depends(page_params)]
AUTH_ERRORS = {**E401, **E403}


@router.get(
    "",
    response_model=NotificationListResponse,
    responses=AUTH_ERRORS,
    summary="Your notifications",
    description="Newest first. `unread_only=true` for the badge list; `unread_count` is always included.",
)
def list_notifications(
    current: CurrentUser,
    db: DbSession,
    page: Page,
    unread_only: bool = False,
    kind: Annotated[str | None, Query(max_length=40)] = None,
) -> NotificationListResponse:
    rows, total, unread = notifications.list_for_user(
        db, current.account.id, unread_only=unread_only, kind=kind, limit=page.limit, offset=page.offset
    )
    return NotificationListResponse(
        data=[NotificationResponse.of(r) for r in rows],
        pagination=Pagination(limit=page.limit, offset=page.offset, total=total),
        unread_count=unread,
    )


@router.post(
    "/{notification_id}/read",
    response_model=NotificationResponse,
    responses={**AUTH_ERRORS, 404: {"model": ErrorResponse, "description": "Not found, or not yours"}},
    summary="Mark one notification as read",
)
def mark_read(notification_id: uuid.UUID, current: CurrentUser, db: DbSession) -> NotificationResponse:
    return NotificationResponse.of(notifications.mark_read(db, current.account.id, notification_id))


@router.post("/read-all", response_model=MarkAllReadResponse, responses=AUTH_ERRORS, summary="Mark all as read")
def mark_all_read(current: CurrentUser, db: DbSession) -> MarkAllReadResponse:
    return MarkAllReadResponse(marked_read=notifications.mark_all_read(db, current.account.id))


@summary_router.get(
    "/monthly-summary",
    response_model=MonthlySummaryResponse,
    responses={**AUTH_ERRORS, 422: {"model": ErrorResponse}},
    summary="Monthly split summary",
    description="Salary received, allocations, transfers and balances for a Lagos calendar month, from the ledger. "
    "`month=YYYY-MM`, default the current month (then `complete` is false: month to date). The scheduler sends the "
    "same summary as a notification on the 1st of each month for the month before.",
)
def monthly_summary(
    current: CurrentUser,
    db: DbSession,
    month: Annotated[str | None, Query(pattern=r"^\d{4}-\d{2}$", examples=["2026-11"])] = None,
) -> MonthlySummaryResponse:
    chosen = month or summaries.month_key(today_in_lagos())
    return MonthlySummaryResponse.of(summaries.monthly_summary(db, current.account.id, chosen, utcnow()))
