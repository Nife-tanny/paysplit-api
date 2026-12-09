"""Dashboard and balances (FR-21), stage 9.

One call gives a frontend everything for the home screen. Every amount comes from the ledger
or from records the ledger agrees with, so "dashboard values agree with authoritative financial
records". Rules FR-21 spells out, and where they are kept:
- salary received, wallet allocations and beneficiary transfers are separate numbers; moving
  money into a wallet is never counted as new money in;
- pending transfers are shown as "in transit", never as sent;
- the expected salary date is labelled as an estimate;
- prompts tell the user the next setup step; Run Now is offered only with unallocated funds.
"""

import uuid
from dataclasses import dataclass, field
from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.salary import SalaryAccount, SalaryAccountStatus
from app.models.split import SplitExecution
from app.models.user import User
from app.services import history, notifications, split_rules, splits, summaries
from app.services import wallets as wallet_service
from app.services.eligibility import blocker_for
from app.services.salary_date import next_expected_date, today_in_lagos
from app.services.wallets import WalletView


@dataclass
class Prompt:
    code: str
    message: str
    action: str


@dataclass
class Balances:
    salary_kobo: int  # everything in the salary account (ledger)
    available_for_run_now_kobo: int  # salary balance minus money earmarked for a payment's own split
    wallets_total_kobo: int
    in_transit_kobo: int  # set aside for beneficiary transfers not confirmed yet
    wallets: list[WalletView] = field(default_factory=list)

    @property
    def total_kobo(self) -> int:
        """Everything PaySplit holds for the user: salary + wallets + transfers still on their way."""
        return self.salary_kobo + self.wallets_total_kobo + self.in_transit_kobo


@dataclass
class Dashboard:
    user: User
    salary_account: SalaryAccount | None
    balances: Balances
    month: summaries.MonthlySummary
    next_expected_salary_date: date | None
    active_rules: int
    recent_splits: list[SplitExecution]
    recent_transactions: list[history.TxnView]
    unread_notifications: int
    prompts: list[Prompt]
    run_now_available: bool
    run_now_reason: str | None


def balances(db: Session, user_id: uuid.UUID) -> Balances:
    views, _ = wallet_service.list_wallets(db, user_id, category=None, include_deleted=False, limit=100, offset=0)
    return Balances(
        salary_kobo=splits.salary_balance(db, user_id),
        available_for_run_now_kobo=splits.run_now_available(db, user_id),
        wallets_total_kobo=sum(v.balance_kobo for v in views),
        in_transit_kobo=history.in_transit_kobo(db, user_id),
        wallets=views,
    )


def _prompts(user: User, account: SalaryAccount | None, active_rules: int) -> list[Prompt]:
    prompts: list[Prompt] = []
    blocker = blocker_for(user)
    if blocker is not None:
        prompts.append(Prompt(blocker.code, blocker.message, blocker.next_step or ""))
    elif account is None or account.status != SalaryAccountStatus.ACTIVE.value:
        prompts.append(
            Prompt(
                "salary_account_missing",
                "Open your salary account to receive salary through PaySplit.",
                "POST /v1/salary-account",
            )
        )
    if user.expected_salary_day is None:
        prompts.append(Prompt("salary_date_missing", "Tell us when you usually get paid.", "PUT /v1/me/salary-date"))
    if active_rules == 0:
        prompts.append(
            Prompt(
                "no_active_rules",
                "You have no active split rules: salary will stay in your salary account.",
                "POST /v1/split-rules, then activate it",
            )
        )
    return prompts


def build(db: Session, user: User, now: datetime) -> Dashboard:
    account = db.scalars(select(SalaryAccount).where(SalaryAccount.user_id == user.id)).one_or_none()
    money = balances(db, user.id)
    today = today_in_lagos(now)
    month = summaries.monthly_summary(db, user.id, summaries.month_key(today), now)
    rules = split_rules.summary(db, user.id)
    recent_splits, _ = splits.list_executions(db, user_id=user.id, trigger=None, status=None, limit=3, offset=0)
    can_run = blocker_for(user) is None and money.available_for_run_now_kobo > 0 and rules.active_count > 0
    if blocker_for(user) is not None:
        reason = "verification_required"
    elif rules.active_count == 0:
        reason = "no_active_rules"
    elif money.available_for_run_now_kobo == 0:
        reason = "no_unallocated_funds"
    else:
        reason = None
    return Dashboard(
        user=user,
        salary_account=account,
        balances=money,
        month=month,
        next_expected_salary_date=(
            next_expected_date(user.expected_salary_day, today) if user.expected_salary_day else None
        ),
        active_rules=rules.active_count,
        recent_splits=recent_splits,
        recent_transactions=history.dashboard_recent(db, user.id),
        unread_notifications=notifications.list_for_user(db, user.id, unread_only=True, kind=None, limit=1, offset=0)[
            2
        ],
        prompts=_prompts(user, account, rules.active_count),
        run_now_available=can_run,
        run_now_reason=reason,
    )
