"""Scheduler job runs (stage 8).

One row per (job, period). The UNIQUE (job, period_key) constraint is what stops the same job
running twice for the same period, even if two scheduler ticks arrive at once:
- daily jobs use the Lagos date as the period ("2026-12-09"),
- the monthly summary uses the month it summarises ("2026-11"),
- jobs that run on every tick use a 5-minute window in UTC ("tick:2026-12-09T18:40").

A row is a lease, like a payout claim in stage 7: "running" with lease_expires_at in the
future means "someone is doing this right now". If that process crashed, the lease runs out
and the next tick takes the row over (attempts + 1). A failed run is retried on the next tick.
"""

from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, Index, Integer, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, Timestamps, UUIDPrimaryKey


class RunStatus(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class RunTrigger(StrEnum):
    CRON = "cron"  # the GitHub Actions schedule called the protected tick endpoint
    ADMIN = "admin"  # an admin pressed "run the scheduler now"


_in = lambda values: ", ".join(f"'{v.value}'" for v in values)  # noqa: E731


class SchedulerRun(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "scheduler_runs"
    __table_args__ = (
        UniqueConstraint("job", "period_key", name="uq_scheduler_runs_job_period"),
        CheckConstraint(f"status IN ({_in(RunStatus)})", name="status_valid"),
        CheckConstraint(f"trigger IN ({_in(RunTrigger)})", name="trigger_valid"),
        CheckConstraint("attempts >= 1", name="attempts_positive"),
        CheckConstraint("(status = 'running') = (finished_at IS NULL)", name="finished_matches_status"),
        Index("ix_scheduler_runs_job_started", "job", "started_at"),
    )

    job: Mapped[str] = mapped_column(String(40), nullable=False)
    period_key: Mapped[str] = mapped_column(String(40), nullable=False)
    trigger: Mapped[str] = mapped_column(String(10), nullable=False)
    status: Mapped[str] = mapped_column(String(10), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    lease_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Counts only (e.g. {"split": 2}): never personal data.
    result: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    # The exception class name only: messages can contain data we don't want stored.
    error: Mapped[str | None] = mapped_column(String(200))
