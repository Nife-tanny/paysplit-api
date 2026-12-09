"""Shapes for notifications, notification preferences (stage 11) and the monthly summary (stage 8)."""

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.notification import Notification
from app.schemas.common import Money, Pagination
from app.services.summaries import MonthlySummary


class NotificationEmail(BaseModel):
    status: str = Field(
        description="pending (queued), sending, sent, failed (gave up after 5 tries), skipped (turned off by you, "
        "or the account is disabled).",
        examples=["sent"],
    )
    sent_at: datetime | None


class NotificationResponse(BaseModel):
    id: uuid.UUID
    kind: str = Field(
        description="What happened: new_login, verification_result, salary_received, split_executed, "
        "insufficient_funds, transfer_retrying, transfer_failed, transfer_receipt, upcoming_split, monthly_summary."
    )
    category: str = Field(description="The preference group: security, verification, salary, splits, transfers, ...")
    mandatory: bool = Field(description="Security and service notices: always emailed, whatever your preferences.")
    title: str
    body: str
    data: dict[str, Any] = Field(description="Machine-readable details (amounts in kobo, dates). No sensitive data.")
    read: bool
    read_at: datetime | None
    created_at: datetime
    email: NotificationEmail

    @classmethod
    def of(cls, row: Notification) -> "NotificationResponse":
        return cls(
            id=row.id,
            kind=row.kind,
            category=row.category,
            mandatory=row.mandatory,
            title=row.title,
            body=row.body,
            data=row.data,
            read=row.read_at is not None,
            read_at=row.read_at,
            created_at=row.created_at,
            email=NotificationEmail(status=row.email_status, sent_at=row.email_sent_at),
        )


class NotificationListResponse(BaseModel):
    data: list[NotificationResponse]
    pagination: Pagination
    unread_count: int


class MarkAllReadResponse(BaseModel):
    marked_read: int


class EmailPreferences(BaseModel):
    """The optional emails. true = send it. Mandatory notices are not listed: they can't be turned off."""

    salary: bool = Field(description="Salary received.")
    splits: bool = Field(description="Split results and rules skipped for insufficient funds.")
    transfers: bool = Field(description="A transfer is being retried (a final failure is always sent).")
    receipts: bool = Field(description="A receipt for each successful transfer.")
    reminders: bool = Field(description="Upcoming split reminders.")
    summaries: bool = Field(description="Monthly split summary.")


class AlwaysSent(BaseModel):
    category: str
    kinds: list[str]
    description: str


class NotificationPreferencesResponse(BaseModel):
    email: EmailPreferences
    always_sent: list[AlwaysSent] = Field(description="Mandatory notices, emailed whatever the switches say.")
    in_app: str = Field(description="Every notification is always kept in your in-app list.")
    updated_at: datetime | None = Field(description="null = never changed (everything on).")


class NotificationPreferencesUpdate(BaseModel):
    """Send only the switches you want to change."""

    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{"email": {"receipts": False}}]})

    email: dict[str, bool] = Field(description='e.g. {"receipts": false, "summaries": true}')

    @model_validator(mode="after")
    def _known_and_optional(self) -> "NotificationPreferencesUpdate":
        if not self.email:
            raise ValueError("Send at least one preference to change.")
        return self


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
