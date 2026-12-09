"""Shapes for in-app notifications and the monthly summary (stage 8; stage 11 adds preferences)."""

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from app.models.notification import Notification
from app.schemas.common import Money, Pagination
from app.services.summaries import MonthlySummary


class NotificationResponse(BaseModel):
    id: uuid.UUID
    kind: str = Field(description="What happened, e.g. upcoming_split, monthly_summary.")
    title: str
    body: str
    data: dict[str, Any] = Field(description="Machine-readable details (amounts in kobo, dates). No sensitive data.")
    read: bool
    read_at: datetime | None
    created_at: datetime

    @classmethod
    def of(cls, row: Notification) -> "NotificationResponse":
        return cls(
            id=row.id,
            kind=row.kind,
            title=row.title,
            body=row.body,
            data=row.data,
            read=row.read_at is not None,
            read_at=row.read_at,
            created_at=row.created_at,
        )


class NotificationListResponse(BaseModel):
    data: list[NotificationResponse]
    pagination: Pagination
    unread_count: int


class MarkAllReadResponse(BaseModel):
    marked_read: int


class MonthlySummaryResponse(BaseModel):
    month: str = Field(examples=["2026-11"])
    complete: bool = Field(description="False while the month is still running (figures are month to date).")
    reconciles: bool = Field(description="opening + money in - money out == closing (always true; checked live).")
    opening_salary_balance: Money
    salary_received: Money
    salary_payments: int
    allocated_to_wallets: Money
    set_aside_for_beneficiaries: Money
    returned_from_failed_transfers: Money
    moved_from_wallets: Money
    closing_salary_balance: Money
    opening_wallets_balance: Money
    closing_wallets_balance: Money
    split_runs: dict[str, int] = Field(description="Number of split runs by status.")
    rules_skipped: int
    transfers_succeeded: int
    transfers_succeeded_amount: Money
    transfers_failed: int
    transfers_failed_amount: Money
    transfers_in_progress: int
    text: str = Field(description="The same summary in plain words (what the notification says).")

    @classmethod
    def of(cls, s: MonthlySummary) -> "MonthlySummaryResponse":
        m = lambda kobo: Money.of(kobo, s.currency)  # noqa: E731
        return cls(
            month=s.month,
            complete=s.complete,
            reconciles=s.reconciles,
            opening_salary_balance=m(s.opening_salary_kobo),
            salary_received=m(s.salary_received_kobo),
            salary_payments=s.salary_payments,
            allocated_to_wallets=m(s.allocated_to_wallets_kobo),
            set_aside_for_beneficiaries=m(s.set_aside_for_beneficiaries_kobo),
            returned_from_failed_transfers=m(s.returned_from_failed_transfers_kobo),
            moved_from_wallets=m(s.moved_from_wallets_kobo),
            closing_salary_balance=m(s.closing_salary_kobo),
            opening_wallets_balance=m(s.opening_wallets_kobo),
            closing_wallets_balance=m(s.closing_wallets_kobo),
            split_runs=s.split_runs,
            rules_skipped=s.rules_skipped,
            transfers_succeeded=s.transfers_succeeded,
            transfers_succeeded_amount=m(s.transfers_succeeded_kobo),
            transfers_failed=s.transfers_failed,
            transfers_failed_amount=m(s.transfers_failed_kobo),
            transfers_in_progress=s.transfers_in_progress,
            text=s.text(),
        )
