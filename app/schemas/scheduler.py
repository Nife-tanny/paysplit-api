"""Shapes for the scheduler endpoints (stage 8)."""

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from app.models.scheduler import RunStatus, RunTrigger, SchedulerRun
from app.schemas.common import Pagination


class JobReportResponse(BaseModel):
    job: str
    period_key: str | None = Field(
        description="The period this run counts for: a 5-minute window, a Lagos date or a month."
    )
    outcome: str = Field(
        description="succeeded, failed, not_due (before 8 AM Lagos for daily/monthly jobs), skipped_already_done "
        "(this period already ran), skipped_running (another tick is running it), skipped_gave_up (failed 5 times; "
        "an admin run retries it)."
    )
    result: dict[str, Any] = Field(description="Counts only, never personal data.")
    run_id: uuid.UUID | None


class TickResponse(BaseModel):
    ran_at: datetime
    trigger: RunTrigger
    jobs: list[JobReportResponse]


class AdminRunRequest(BaseModel):
    jobs: list[str] | None = Field(
        default=None, description="Only these jobs (names from GET /v1/admin/scheduler/jobs). Empty = all due jobs."
    )


class RunResponse(BaseModel):
    id: uuid.UUID
    job: str
    period_key: str
    trigger: RunTrigger
    status: RunStatus
    attempts: int
    started_at: datetime
    finished_at: datetime | None
    result: dict[str, Any]
    error: str | None

    @classmethod
    def of(cls, run: SchedulerRun) -> "RunResponse":
        return cls(
            id=run.id,
            job=run.job,
            period_key=run.period_key,
            trigger=RunTrigger(run.trigger),
            status=RunStatus(run.status),
            attempts=run.attempts,
            started_at=run.started_at,
            finished_at=run.finished_at,
            result=run.result,
            error=run.error,
        )


class JobInfo(BaseModel):
    name: str
    cadence: str = Field(
        description="tick (every scheduler call), daily or monthly (Lagos time, after the daily hour)."
    )
    description: str
    last_run: RunResponse | None


class JobsResponse(BaseModel):
    timezone: str
    daily_hour: int = Field(description="Daily and monthly jobs start at this hour, Lagos time.")
    tick_endpoint_configured: bool = Field(description="True when SCHEDULER_TOKEN is set (the cron can call the tick).")
    jobs: list[JobInfo]


class RunListResponse(BaseModel):
    data: list[RunResponse]
    pagination: Pagination
