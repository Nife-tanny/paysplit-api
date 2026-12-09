"""Scheduler endpoints (stage 8).

- POST /v1/internal/scheduler/tick: called every 10 minutes by the GitHub Actions schedule
  (.github/workflows/keepalive.yml). Protected by a shared secret in the X-Scheduler-Token
  header, not by a user login: the caller is a machine. If SCHEDULER_TOKEN isn't set on the
  server, the endpoint answers 503 and does nothing: it is never open.
- Admin endpoints: run the scheduler now, see the jobs and their run history.
"""

import hmac
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query
from starlette.concurrency import run_in_threadpool

from app.api.auth import E401, E403
from app.api.deps import Ctx, CurrentAdmin, DbSession, Mailer
from app.core.config import get_settings
from app.core.errors import AppError, ErrorResponse
from app.core.rate_limit import RateLimit
from app.db.base import utcnow
from app.models.scheduler import RunStatus, RunTrigger
from app.providers.registry import get_payment_router
from app.providers.router import RegionRouter
from app.schemas.common import PageParams, Pagination, page_params
from app.schemas.scheduler import (
    AdminRunRequest,
    JobInfo,
    JobReportResponse,
    JobsResponse,
    RunListResponse,
    RunResponse,
    TickResponse,
)
from app.services import audit, scheduler

internal_router = APIRouter(prefix="/v1/internal/scheduler", tags=["Scheduler"])
admin_router = APIRouter(prefix="/v1/admin/scheduler", tags=["Admin scheduler"])

PaymentRouter = Annotated[RegionRouter, Depends(get_payment_router)]
Page = Annotated[PageParams, Depends(page_params)]
AUTH_ERRORS = {**E401, **E403}


def _check_token(token: str | None) -> None:
    configured = get_settings().scheduler_token
    if configured is None:
        raise AppError("scheduler_not_configured", "The scheduler token is not configured on the server.", 503)
    # compare_digest takes the same time whether the first or the last character is wrong,
    # so an attacker can't guess the token one character at a time by measuring response times.
    if not token or not hmac.compare_digest(token.encode(), configured.get_secret_value().encode()):
        raise AppError("unauthorized", "Missing or invalid scheduler token.", 401)


def _response(reports: list[scheduler.JobReport], trigger: RunTrigger, ran_at) -> TickResponse:  # noqa: ANN001
    return TickResponse(
        ran_at=ran_at,
        trigger=trigger,
        jobs=[
            JobReportResponse(job=r.job, period_key=r.period_key, outcome=r.outcome, result=r.result, run_id=r.run_id)
            for r in reports
        ],
    )


@internal_router.post(
    "/tick",
    response_model=TickResponse,
    responses={
        401: {"model": ErrorResponse, "description": "Missing or wrong X-Scheduler-Token"},
        503: {"model": ErrorResponse, "description": "SCHEDULER_TOKEN is not set on the server"},
    },
    summary="Run every due background job once (machine-to-machine)",
    description="Called by the GitHub Actions schedule every 10 minutes with the `X-Scheduler-Token` header. "
    "Safe to call any number of times: each job runs at most once per period, and the work itself is idempotent.",
    dependencies=[Depends(RateLimit("scheduler_tick", limit=10, window_seconds=60))],
)
async def tick(
    db: DbSession,
    payment_router: PaymentRouter,
    mailer: Mailer,
    x_scheduler_token: Annotated[str | None, Header()] = None,
) -> TickResponse:
    _check_token(x_scheduler_token)
    now = utcnow()
    reports = await scheduler.tick(
        db, payment_router.payments_for, trigger=RunTrigger.CRON, now=now, email_sender=mailer
    )
    return _response(reports, RunTrigger.CRON, now)


@admin_router.post(
    "/run",
    response_model=TickResponse,
    responses={**AUTH_ERRORS, 422: {"model": ErrorResponse}},
    summary="Run the scheduler now (admin)",
    description="Runs the due jobs immediately, like a tick. Money jobs (missed splits, pay-in and payout "
    "reconciliation) always run; daily and monthly jobs that already succeeded for their period are skipped "
    "(`skipped_already_done`), so pressing it twice never sends a reminder or summary twice. A job that gave up "
    "after 5 failures is retried.",
    dependencies=[Depends(RateLimit("admin_scheduler_run", limit=10, window_seconds=60))],
)
async def admin_run(
    current: CurrentAdmin,
    db: DbSession,
    ctx: Ctx,
    payment_router: PaymentRouter,
    mailer: Mailer,
    body: AdminRunRequest | None = None,
) -> TickResponse:
    only = body.jobs if body and body.jobs else None
    unknown = sorted(set(only or []) - set(scheduler.JOB_NAMES))
    if unknown:
        raise AppError("unknown_job", f"Unknown job(s): {', '.join(unknown)}.", 422, details={"jobs": unknown})
    now = utcnow()
    reports = await scheduler.tick(
        db, payment_router.payments_for, trigger=RunTrigger.ADMIN, now=now, only=only, email_sender=mailer
    )

    def _audit() -> None:
        audit.record(
            db,
            ctx,
            "admin.scheduler_run",
            actor_type="admin",
            actor_id=current.account.id,
            details={"outcomes": {r.job: r.outcome for r in reports}},
        )
        db.commit()

    await run_in_threadpool(_audit)
    return _response(reports, RunTrigger.ADMIN, now)


@admin_router.get(
    "/jobs",
    response_model=JobsResponse,
    responses=AUTH_ERRORS,
    summary="Scheduler jobs and their latest run (admin)",
)
def admin_jobs(current: CurrentAdmin, db: DbSession) -> JobsResponse:
    settings = get_settings()
    latest = scheduler.last_runs(db)
    return JobsResponse(
        timezone=settings.timezone,
        daily_hour=settings.scheduler_daily_hour,
        tick_endpoint_configured=settings.scheduler_token is not None,
        jobs=[
            JobInfo(
                name=spec.name,
                cadence=spec.cadence.value,
                description=spec.description,
                last_run=RunResponse.of(latest[spec.name]) if spec.name in latest else None,
            )
            for spec in scheduler.JOBS
        ],
    )


@admin_router.get(
    "/runs",
    response_model=RunListResponse,
    responses=AUTH_ERRORS,
    summary="Scheduler run history (admin)",
    description="Newest first. Filter by `job` and `status` (running, succeeded, failed).",
)
def admin_runs(
    current: CurrentAdmin,
    db: DbSession,
    page: Page,
    job: Annotated[str | None, Query(max_length=40)] = None,
    status: Annotated[RunStatus | None, Query()] = None,
) -> RunListResponse:
    rows, total = scheduler.list_runs(db, job=job, status=status, limit=page.limit, offset=page.offset)
    return RunListResponse(
        data=[RunResponse.of(r) for r in rows], pagination=Pagination(limit=page.limit, offset=page.offset, total=total)
    )
