"""Monthly split summary (Scope: "a monthly split summary"; FR-24), stage 8.

Everything money-related comes from the LEDGER, so the summary always reconciles:
    opening salary balance + money in - money out == closing salary balance.
Counts (split runs, skipped rules, transfers) come from the split and payout records.

Months are Lagos calendar months: "2026-11" = 1 Nov 00:00 to 1 Dec 00:00, Lagos time.
"""

import re
import uuid
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import AppError
from app.models.ledger import AccountType, LedgerAccount, LedgerTransaction, TransactionKind
from app.models.payout import Payout, PayoutStatus
from app.models.salary import PaymentStatus, SalaryPayment
from app.models.split import AllocationStatus, SplitAllocation, SplitExecution
from app.schemas.common import format_kobo
from app.services import ledger

MONTH_PATTERN = re.compile(r"^(20[2-9][0-9])-(0[1-9]|1[0-2])$")
CURRENCY = "NGN"


def lagos() -> ZoneInfo:
    return ZoneInfo(get_settings().timezone)


def parse_month(month: str) -> tuple[int, int]:
    match = MONTH_PATTERN.match(month)
    if match is None:
        raise AppError("invalid_month", "Use the format YYYY-MM, e.g. 2026-11.", status_code=422)
    return int(match.group(1)), int(match.group(2))


def month_key(day: date) -> str:
    return f"{day.year:04d}-{day.month:02d}"


def previous_month(today: date) -> str:
    year, month = (today.year - 1, 12) if today.month == 1 else (today.year, today.month - 1)
    return f"{year:04d}-{month:02d}"


def month_bounds(month: str) -> tuple[datetime, datetime]:
    """[start, end) of a Lagos calendar month, as timezone-aware datetimes."""
    year, number = parse_month(month)
    next_year, next_number = (year + 1, 1) if number == 12 else (year, number + 1)
    zone = lagos()
    return (
        datetime.combine(date(year, number, 1), time(0), tzinfo=zone),
        datetime.combine(date(next_year, next_number, 1), time(0), tzinfo=zone),
    )


@dataclass
class MonthlySummary:
    month: str
    complete: bool  # False = the month isn't over yet (month to date)
    currency: str
    # --- Salary account (from the ledger) ---
    opening_salary_kobo: int
    salary_received_kobo: int
    allocated_to_wallets_kobo: int  # net of reversals
    set_aside_for_beneficiaries_kobo: int  # reserved for transfers (pending or sent)
    returned_from_failed_transfers_kobo: int
    moved_from_wallets_kobo: int  # FR-11 moves back into the salary account
    closing_salary_kobo: int
    # --- Wallets (from the ledger) ---
    opening_wallets_kobo: int
    closing_wallets_kobo: int
    # --- Records ---
    salary_payments: int
    split_runs: dict[str, int] = field(default_factory=dict)  # by status
    rules_skipped: int = 0
    transfers_succeeded: int = 0
    transfers_succeeded_kobo: int = 0
    transfers_failed: int = 0
    transfers_failed_kobo: int = 0
    transfers_in_progress: int = 0

    @property
    def reconciles(self) -> bool:
        money_in = self.salary_received_kobo + self.returned_from_failed_transfers_kobo + self.moved_from_wallets_kobo
        money_out = self.allocated_to_wallets_kobo + self.set_aside_for_beneficiaries_kobo
        return self.opening_salary_kobo + money_in - money_out == self.closing_salary_kobo

    def as_dict(self) -> dict[str, Any]:
        return {**asdict(self), "reconciles": self.reconciles}

    def text(self) -> str:
        """Plain-language body for the in-app notification and the email (stage 11)."""
        f = lambda kobo: format_kobo(kobo, self.currency)  # noqa: E731
        label = month_label(self.month) + ("" if self.complete else " so far")
        runs = sum(self.split_runs.values())
        lines = [
            f"Your PaySplit summary for {label}.",
            f"Salary received: {f(self.salary_received_kobo)} ({self.salary_payments} payment"
            f"{'' if self.salary_payments == 1 else 's'}).",
            f"Moved to your wallets: {f(self.allocated_to_wallets_kobo)}.",
            f"Sent to beneficiaries: {f(self.transfers_succeeded_kobo)} ({self.transfers_succeeded} confirmed"
            f" transfer{'' if self.transfers_succeeded == 1 else 's'}).",
        ]
        if self.transfers_failed:
            lines.append(
                f"Failed transfers returned to your salary account: {f(self.returned_from_failed_transfers_kobo)}"
                f" ({self.transfers_failed})."
            )
        if self.transfers_in_progress:
            lines.append(f"Transfers still in progress: {self.transfers_in_progress}.")
        if self.rules_skipped:
            lines.append(f"Rules skipped (not enough funds or limits): {self.rules_skipped}.")
        lines.append(f"Split runs: {runs}.")
        lines.append(f"Salary account balance at the end of the period: {f(self.closing_salary_kobo)}.")
        lines.append(f"Total in your wallets: {f(self.closing_wallets_kobo)}.")
        return "\n".join(lines)


def month_label(month: str) -> str:
    year, number = parse_month(month)
    return date(year, number, 1).strftime("%B %Y")


def _account_ids(db: Session, user_id: uuid.UUID) -> tuple[list[uuid.UUID], list[uuid.UUID]]:
    rows = db.execute(
        select(LedgerAccount.id, LedgerAccount.type).where(
            LedgerAccount.user_id == user_id,
            LedgerAccount.type.in_([AccountType.USER_SALARY.value, AccountType.USER_WALLET.value]),
        )
    ).all()
    salary = [account_id for account_id, kind in rows if kind == AccountType.USER_SALARY.value]
    wallets = [account_id for account_id, kind in rows if kind == AccountType.USER_WALLET.value]
    return salary, wallets


def monthly_summary(db: Session, user_id: uuid.UUID, month: str, now: datetime) -> MonthlySummary:
    start, end = month_bounds(month)
    if start > now:
        raise AppError("month_in_future", "That month hasn't started yet.", status_code=422)
    complete = end <= now
    cutoff = end if complete else now

    salary_ids, wallet_ids = _account_ids(db, user_id)
    salary_open = sum(ledger.balances_at(db, salary_ids, start).values())
    salary_close = sum(ledger.balances_at(db, salary_ids, cutoff).values())
    wallets_open = sum(ledger.balances_at(db, wallet_ids, start).values())
    wallets_close = sum(ledger.balances_at(db, wallet_ids, cutoff).values())
    moves = ledger.period_movements(db, salary_ids, start, cutoff)

    def moved(kind: TransactionKind, direction: str) -> int:
        return moves.get((kind.value, direction), 0)

    # A reversed wallet allocation shows as "in" under wallet_allocation: net it off.
    allocated = moved(TransactionKind.WALLET_ALLOCATION, "out") - moved(TransactionKind.WALLET_ALLOCATION, "in")
    payments = (
        db.scalar(
            select(func.count())
            .select_from(SalaryPayment)
            .where(
                SalaryPayment.user_id == user_id,
                SalaryPayment.status == PaymentStatus.CONFIRMED.value,
                SalaryPayment.confirmed_at >= start,
                SalaryPayment.confirmed_at < cutoff,
            )
        )
        or 0
    )
    runs = Counter(
        dict(
            db.execute(
                select(SplitExecution.status, func.count())
                .where(
                    SplitExecution.user_id == user_id,
                    SplitExecution.created_at >= start,
                    SplitExecution.created_at < cutoff,
                )
                .group_by(SplitExecution.status)
            ).all()
        )
    )
    skipped = (
        db.scalar(
            select(func.count())
            .select_from(SplitAllocation)
            .join(SplitExecution, SplitExecution.id == SplitAllocation.execution_id)
            .where(
                SplitAllocation.user_id == user_id,
                SplitAllocation.status == AllocationStatus.SKIPPED.value,
                SplitExecution.created_at >= start,
                SplitExecution.created_at < cutoff,
            )
        )
        or 0
    )

    def finished(status: PayoutStatus) -> tuple[int, int]:
        count, total = db.execute(
            select(func.count(), func.coalesce(func.sum(Payout.amount_kobo), 0)).where(
                Payout.user_id == user_id,
                Payout.status == status.value,
                Payout.completed_at >= start,
                Payout.completed_at < cutoff,
            )
        ).one()
        return int(count), int(total)

    succeeded, succeeded_kobo = finished(PayoutStatus.SUCCESS)
    failed, failed_kobo = finished(PayoutStatus.FAILED)
    in_progress = (
        db.scalar(
            select(func.count())
            .select_from(Payout)
            .where(
                Payout.user_id == user_id,
                Payout.status.in_([PayoutStatus.PENDING.value, PayoutStatus.RETRYING.value]),
                Payout.created_at < cutoff,
            )
        )
        or 0
    )

    return MonthlySummary(
        month=month,
        complete=complete,
        currency=CURRENCY,
        opening_salary_kobo=salary_open,
        salary_received_kobo=moved(TransactionKind.SALARY_RECEIPT, "in"),
        allocated_to_wallets_kobo=allocated,
        set_aside_for_beneficiaries_kobo=moved(TransactionKind.BENEFICIARY_TRANSFER, "out"),
        returned_from_failed_transfers_kobo=moved(TransactionKind.BENEFICIARY_TRANSFER, "in"),
        moved_from_wallets_kobo=moved(TransactionKind.WALLET_TO_SALARY, "in")
        - moved(TransactionKind.WALLET_TO_SALARY, "out"),
        closing_salary_kobo=salary_close,
        opening_wallets_kobo=wallets_open,
        closing_wallets_kobo=wallets_close,
        salary_payments=int(payments),
        split_runs={str(k): int(v) for k, v in runs.items()},
        rules_skipped=int(skipped),
        transfers_succeeded=succeeded,
        transfers_succeeded_kobo=succeeded_kobo,
        transfers_failed=failed,
        transfers_failed_kobo=failed_kobo,
        transfers_in_progress=int(in_progress),
    )


def users_with_activity(db: Session, start: datetime, end: datetime) -> list[uuid.UUID]:
    """Users with any ledger movement in [start, end). Nobody gets an empty summary."""
    return list(
        db.scalars(
            select(LedgerTransaction.user_id)
            .where(
                LedgerTransaction.user_id.is_not(None),
                LedgerTransaction.created_at >= start,
                LedgerTransaction.created_at < end,
            )
            .distinct()
            .order_by(LedgerTransaction.user_id)
        ).all()
    )
