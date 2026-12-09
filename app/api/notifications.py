"""Notifications (in-app list + email copy), notification preferences and the monthly summary.

Stage 8 added the in-app list and the monthly summary; stage 11 adds the email copy, the
preferences (which optional emails you want) and the mandatory security/service notices.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.api.auth import E401, E403
from app.api.deps import Ctx, CurrentUser, DbSession
from app.core.errors import AppError, ErrorResponse
from app.db.base import utcnow
from app.schemas.common import PageParams, Pagination, page_params
from app.schemas.notifications import (
    AlwaysSent,
    EmailPreferences,
    MarkAllReadResponse,
    MonthlySummaryResponse,
    NotificationListResponse,
    NotificationPreferencesResponse,
    NotificationPreferencesUpdate,
    NotificationResponse,
)
from app.services import audit, notifications, summaries
from app.services.notifications import CATEGORY_DESCRIPTIONS, KINDS, PREFERENCE_FIELDS, Category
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
    description="Newest first. `unread_only=true` for the badge list; `unread_count` is always included. "
    "Filter by `kind` or `category`. Each item says whether it was also emailed (`email.status`).",
)
def list_notifications(
    current: CurrentUser,
    db: DbSession,
    page: Page,
    unread_only: bool = False,
    kind: Annotated[str | None, Query(max_length=40)] = None,
    category: Annotated[Category | None, Query()] = None,
) -> NotificationListResponse:
    rows, total, unread = notifications.list_for_user(
        db,
        current.account.id,
        unread_only=unread_only,
        kind=kind,
        category=category.value if category else None,
        limit=page.limit,
        offset=page.offset,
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


def _preferences(db: DbSession, user_id: uuid.UUID) -> NotificationPreferencesResponse:
    switches = notifications.preferences_for(db, user_id)
    row = notifications.preference_row(db, user_id)
    mandatory: dict[str, list[str]] = {}
    for kind, spec in KINDS.items():
        if spec.mandatory:
            mandatory.setdefault(spec.category.value, []).append(kind)
    descriptions = {
        Category.SECURITY.value: CATEGORY_DESCRIPTIONS[Category.SECURITY],
        Category.VERIFICATION.value: CATEGORY_DESCRIPTIONS[Category.VERIFICATION],
        Category.TRANSFERS.value: "A transfer that finally failed (the money went back to your salary account).",
    }
    return NotificationPreferencesResponse(
        email=EmailPreferences(**{category.value: enabled for category, enabled in switches.items()}),
        always_sent=[
            AlwaysSent(category=category, kinds=kinds, description=descriptions[category])
            for category, kinds in mandatory.items()
        ],
        in_app="Every notification, optional or not, is always kept in your in-app list (GET /v1/notifications).",
        updated_at=row.updated_at if row else None,
    )


@summary_router.get(
    "/notification-preferences",
    response_model=NotificationPreferencesResponse,
    responses=AUTH_ERRORS,
    summary="Your notification preferences",
    description="Which optional emails you get. Security and service notices (new sign-in, verification result, "
    "a transfer that failed) are always sent and can't be turned off (FR-24).",
)
def get_preferences(current: CurrentUser, db: DbSession) -> NotificationPreferencesResponse:
    return _preferences(db, current.account.id)


@summary_router.patch(
    "/notification-preferences",
    response_model=NotificationPreferencesResponse,
    responses={**AUTH_ERRORS, 422: {"model": ErrorResponse, "description": "Unknown or mandatory category"}},
    summary="Change your notification preferences",
    description='Send only what you want to change, e.g. `{"email": {"receipts": false}}`. Allowed keys: '
    + ", ".join(c.value for c in PREFERENCE_FIELDS)
    + ". `security` and `verification` answer 422 `notification_mandatory`. Preferences only change emails: "
    "in-app notifications are always kept, and money moves exactly the same way.",
)
def update_preferences(
    body: NotificationPreferencesUpdate, current: CurrentUser, db: DbSession, ctx: Ctx
) -> NotificationPreferencesResponse:
    user_id = current.account.id
    changes: dict[Category, bool] = {}
    for key, enabled in body.email.items():
        try:
            changes[Category(key)] = enabled
        except ValueError as exc:
            raise AppError(
                "unknown_notification_category",
                f"Unknown notification category: {key}.",
                422,
                details={"allowed": [c.value for c in PREFERENCE_FIELDS]},
            ) from exc
    changed = notifications.update_preferences(db, user_id, changes)
    if changed:
        audit.record(
            db,
            ctx,
            "user.notification_preferences_updated",
            actor_type="user",
            actor_id=user_id,
            target_type="user",
            target_id=user_id,
            details={"email": changed},
        )
    db.commit()
    return _preferences(db, user_id)
