"""Admin views (FR-30 to FR-33), stage 10.

Read-only views over the same records the customer endpoints use, plus the admin's own
profile settings. Rules that shape them:
- Admin endpoints need an ADMIN token (customer tokens are refused: FR-29).
- Opening a user's details is itself a sensitive action: it is written to the audit log.
- Destination account numbers are masked for admins too (FR-31: "sensitive account data
  appropriately masked"); phone numbers are partly masked; BVN/NIN are never stored at all.
- Admin test pay-ins are counted separately from live salary (FR-32: test activity must not be
  represented as a live customer salary receipt).
"""

import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import String, cast, exists, func, or_, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import AppError
from app.models.admin import Admin
from app.models.beneficiary import Beneficiary
from app.models.kyc import KycStatus
from app.models.ledger import LedgerAccount
from app.models.payout import Payout
from app.models.salary import PaymentSource, PaymentStatus, SalaryAccount, SalaryAccountStatus, SalaryPayment
from app.models.split import SplitAllocation, SplitExecution
from app.models.split_rule import SplitRule
from app.models.user import User
from app.models.wallet import Wallet
from app.services import audit, ledger, limits, split_planner, splits
from app.services.audit import RequestContext
from app.services.kyc import STATUS_LABELS
from app.services.profile import normalize_phone

APPROVED = KycStatus.APPROVED.value


def mask_phone(phone: str | None) -> str | None:
    """+2348031234567 -> +234803****567 (enough to recognise, not enough to call)."""
    if not phone or len(phone) < 8:
        return phone
    return phone[:7] + "*" * (len(phone) - 10) + phone[-3:]


# ---------------------------------------------------------------------------
# FR-30: platform numbers
# ---------------------------------------------------------------------------


@dataclass
class PlatformStats:
    total_users: int
    verified_users: int
    unverified_users: int
    users_by_kyc_status: dict[str, int]
    users_with_salary_account: int
    eligible_for_payin: int
    live_salary_confirmed_kobo: int  # virtual-account pay-ins (real salary)
    live_salary_payments: int
    test_payins_confirmed_kobo: int  # admin sandbox pay-ins, shown separately (FR-32)
    test_payins: int
    payments_pending: int
    split_runs_by_status: dict[str, int]
    transfers_by_status: dict[str, int]
    transfers_needing_review: int


def platform_stats(db: Session) -> PlatformStats:
    by_status = dict(db.execute(select(User.kyc_status, func.count()).group_by(User.kyc_status)).all())
    total = sum(by_status.values())
    verified = int(by_status.get(APPROVED, 0))
    with_account = (
        db.scalar(
            select(func.count())
            .select_from(SalaryAccount)
            .where(SalaryAccount.status == SalaryAccountStatus.ACTIVE.value)
        )
        or 0
    )
    eligible = (
        db.scalar(
            select(func.count())
            .select_from(User)
            .join(SalaryAccount, SalaryAccount.user_id == User.id)
            .where(User.kyc_status == APPROVED, SalaryAccount.status == SalaryAccountStatus.ACTIVE.value)
        )
        or 0
    )

    def confirmed(source: PaymentSource) -> tuple[int, int]:
        count, amount = db.execute(
            select(func.count(), func.coalesce(func.sum(SalaryPayment.amount_kobo), 0)).where(
                SalaryPayment.status == PaymentStatus.CONFIRMED.value, SalaryPayment.source == source.value
            )
        ).one()
        return int(count), int(amount)

    live_count, live_amount = confirmed(PaymentSource.VIRTUAL_ACCOUNT)
    test_count, test_amount = confirmed(PaymentSource.ADMIN_PAYIN)
    pending = (
        db.scalar(
            select(func.count()).select_from(SalaryPayment).where(SalaryPayment.status == PaymentStatus.PENDING.value)
        )
        or 0
    )
    runs = dict(db.execute(select(SplitExecution.status, func.count()).group_by(SplitExecution.status)).all())
    transfers = dict(db.execute(select(Payout.status, func.count()).group_by(Payout.status)).all())
    review = db.scalar(select(func.count()).select_from(Payout).where(Payout.needs_review_reason.is_not(None))) or 0
    return PlatformStats(
        total_users=total,
        verified_users=verified,
        unverified_users=total - verified,
        users_by_kyc_status={str(k): int(v) for k, v in by_status.items()},
        users_with_salary_account=int(with_account),
        eligible_for_payin=int(eligible),
        live_salary_confirmed_kobo=live_amount,
        live_salary_payments=live_count,
        test_payins_confirmed_kobo=test_amount,
        test_payins=test_count,
        payments_pending=int(pending),
        split_runs_by_status={str(k): int(v) for k, v in runs.items()},
        transfers_by_status={str(k): int(v) for k, v in transfers.items()},
        transfers_needing_review=int(review),
    )


# ---------------------------------------------------------------------------
# FR-30: user list and pay-in eligibility
# ---------------------------------------------------------------------------


def payin_ineligible_reason(user: User, account: SalaryAccount | None) -> str | None:
    """Why an admin can't start a pay-in for this user (FR-30/FR-32), or None if they can."""
    if not user.is_active:
        return "account_disabled"
    if not user.is_kyc_approved:
        return "not_verified"
    if account is None or account.status != SalaryAccountStatus.ACTIVE.value:
        return "no_salary_account"
    return None


INELIGIBLE_MESSAGES = {
    "account_disabled": "The user's account is disabled.",
    "not_verified": "Identity verification is not approved.",
    "no_salary_account": "The user has no active salary account yet.",
}


@dataclass
class UserRow:
    user: User
    salary_account: SalaryAccount | None
    ineligible_reason: str | None

    @property
    def kyc_label(self) -> str:
        return STATUS_LABELS[KycStatus(self.user.kyc_status)]


def list_users(
    db: Session,
    *,
    q: str | None,
    kyc_status: KycStatus | None,
    eligible: bool | None,
    limit: int,
    offset: int,
) -> tuple[list[UserRow], int]:
    has_active_account = exists().where(
        SalaryAccount.user_id == User.id, SalaryAccount.status == SalaryAccountStatus.ACTIVE.value
    )
    is_eligible = (User.is_active.is_(True)) & (User.kyc_status == APPROVED) & has_active_account
    filters: list[Any] = []
    if q:
        needle = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{needle}%"
        filters.append(
            or_(
                User.email.ilike(pattern, escape="\\"),
                (User.first_name + " " + User.last_name).ilike(pattern, escape="\\"),
                cast(User.id, String).ilike(pattern, escape="\\"),
            )
        )
    if kyc_status is not None:
        filters.append(User.kyc_status == kyc_status.value)
    if eligible is not None:
        filters.append(is_eligible if eligible else ~is_eligible)
    total = db.scalar(select(func.count()).select_from(User).where(*filters)) or 0
    users = list(
        db.scalars(
            select(User).where(*filters).order_by(User.created_at.desc(), User.id).limit(limit).offset(offset)
        ).all()
    )
    accounts = {
        a.user_id: a
        for a in db.scalars(select(SalaryAccount).where(SalaryAccount.user_id.in_([u.id for u in users]))).all()
    }
    return [UserRow(u, accounts.get(u.id), payin_ineligible_reason(u, accounts.get(u.id))) for u in users], int(total)


# ---------------------------------------------------------------------------
# FR-30 / FR-31: one user, in full
# ---------------------------------------------------------------------------


@dataclass
class RuleRun:
    """One evaluation of a rule in a split run (FR-31: was it executed, and what happened)."""

    execution_id: uuid.UUID
    salary_payment_id: uuid.UUID | None
    trigger: str
    status: str
    requested_kobo: int
    allocated_kobo: int
    skip_reason: str | None
    transfer_status: str | None
    created_at: datetime


@dataclass
class Destination:
    kind: str  # wallet or beneficiary
    id: uuid.UUID
    name: str
    category: str
    detail: str | None  # bank + masked account number for beneficiaries
    balance_kobo: int | None  # wallets only
    deleted: bool
    rule: SplitRule | None
    recent_runs: list[RuleRun] = field(default_factory=list)


@dataclass
class UserDetail:
    user: User
    salary_account: SalaryAccount | None
    ineligible_reason: str | None
    latest_verification: Any
    salary_kobo: int
    wallets_total_kobo: int
    in_transit_kobo: int
    payments: list[SalaryPayment]
    destinations: list[Destination]
    rules: list[SplitRule]
    executions: list[SplitExecution]


def _get_user(db: Session, user_id: uuid.UUID) -> User:
    user = db.get(User, user_id)
    if user is None:
        raise AppError("not_found", "User not found.", status_code=404)
    return user


def _runs_by_rule(db: Session, rule_ids: list[uuid.UUID], per_rule: int = 5) -> dict[uuid.UUID, list[RuleRun]]:
    if not rule_ids:
        return {}
    rows = db.execute(
        select(SplitAllocation, SplitExecution, Payout.status)
        .join(SplitExecution, SplitExecution.id == SplitAllocation.execution_id)
        .outerjoin(Payout, Payout.split_allocation_id == SplitAllocation.id)
        .where(SplitAllocation.split_rule_id.in_(rule_ids))
        .order_by(SplitExecution.created_at.desc())
    ).all()
    result: dict[uuid.UUID, list[RuleRun]] = {}
    for allocation, execution, transfer_status in rows:
        bucket = result.setdefault(allocation.split_rule_id, [])
        if len(bucket) < per_rule:
            bucket.append(
                RuleRun(
                    execution_id=execution.id,
                    salary_payment_id=execution.salary_payment_id,
                    trigger=execution.trigger,
                    status=allocation.status,
                    requested_kobo=allocation.requested_kobo,
                    allocated_kobo=allocation.allocated_kobo,
                    skip_reason=allocation.skip_reason,
                    transfer_status=transfer_status,
                    created_at=execution.created_at,
                )
            )
    return result


def user_detail(db: Session, ctx: RequestContext, admin_id: uuid.UUID, user_id: uuid.UUID) -> UserDetail:
    from app.schemas.beneficiaries import mask_account_number  # schema helper: one masking rule everywhere
    from app.services import history, kyc

    user = _get_user(db, user_id)
    account = db.scalars(select(SalaryAccount).where(SalaryAccount.user_id == user.id)).one_or_none()
    rules = list(db.scalars(select(SplitRule).where(SplitRule.user_id == user.id).order_by(SplitRule.priority)).all())
    live_rules = [r for r in rules if r.deleted_at is None]
    rule_for = {(r.wallet_id or r.beneficiary_id): r for r in live_rules}
    runs = _runs_by_rule(db, [r.id for r in rules])

    wallet_rows = db.execute(
        select(Wallet, LedgerAccount.id)
        .join(LedgerAccount, LedgerAccount.wallet_id == Wallet.id)
        .where(Wallet.user_id == user.id)
        .order_by(Wallet.created_at)
    ).all()
    amounts = ledger.balances(db, [account_id for _, account_id in wallet_rows])
    destinations: list[Destination] = []
    for wallet, account_id in wallet_rows:
        rule = rule_for.get(wallet.id)
        destinations.append(
            Destination(
                kind="wallet",
                id=wallet.id,
                name=wallet.name,
                category=wallet.category,
                detail=None,
                balance_kobo=amounts[account_id],
                deleted=wallet.is_deleted,
                rule=rule,
                recent_runs=runs.get(rule.id, []) if rule else [],
            )
        )
    for b in db.scalars(select(Beneficiary).where(Beneficiary.user_id == user.id).order_by(Beneficiary.created_at)):
        rule = rule_for.get(b.id)
        destinations.append(
            Destination(
                kind="beneficiary",
                id=b.id,
                name=b.name,
                category=b.category,
                detail=f"{b.bank_name} {mask_account_number(b.account_number)}",
                balance_kobo=None,
                deleted=b.deleted_at is not None,
                rule=rule,
                recent_runs=runs.get(rule.id, []) if rule else [],
            )
        )

    payments = list(
        db.scalars(
            select(SalaryPayment)
            .where(SalaryPayment.user_id == user.id)
            .order_by(SalaryPayment.created_at.desc())
            .limit(20)
        ).all()
    )
    executions, _ = splits.list_executions(db, user_id=user.id, trigger=None, status=None, limit=20, offset=0)
    detail = UserDetail(
        user=user,
        salary_account=account,
        ineligible_reason=payin_ineligible_reason(user, account),
        latest_verification=kyc.latest_verification(db, user.id),
        salary_kobo=splits.salary_balance(db, user.id),
        wallets_total_kobo=sum(d.balance_kobo or 0 for d in destinations if d.kind == "wallet"),
        in_transit_kobo=history.in_transit_kobo(db, user.id),
        payments=payments,
        destinations=destinations,
        rules=rules,
        executions=executions,
    )
    # Looking at a customer's financial details is a sensitive admin action (FR-29).
    audit.record(
        db, ctx, "admin.user_viewed", actor_type="admin", actor_id=admin_id, target_type="user", target_id=user.id
    )
    db.commit()
    return detail


# ---------------------------------------------------------------------------
# FR-32: review before a pay-in
# ---------------------------------------------------------------------------


@dataclass
class PayinPreview:
    user: User
    salary_account: SalaryAccount | None
    ineligible_reason: str | None
    rules: list[SplitRule]
    amount_kobo: int | None
    plan: split_planner.Plan | None
    payin_limit_kobo: int


def payin_preview(db: Session, user_id: uuid.UUID, amount_kobo: int | None) -> PayinPreview:
    """What a pay-in of `amount_kobo` would do, with the SAME planner the real split uses. Moves nothing."""
    from app.services import split_rules

    user = _get_user(db, user_id)
    account = db.scalars(select(SalaryAccount).where(SalaryAccount.user_id == user.id)).one_or_none()
    rules = split_rules.active_rules_in_order(db, user.id)
    plan = None
    if amount_kobo is not None:
        # As if this salary had just arrived: the real automatic split uses at most the payment's own
        # amount (money already in the account stays for Run Now), so the preview does the same.
        plan = split_planner.plan(
            splits.rule_inputs(db, user.id),
            base_kobo=amount_kobo,
            available_kobo=amount_kobo,
            transfers=splits.transfer_allowance(db, user),
        )
    db.rollback()
    return PayinPreview(
        user=user,
        salary_account=account,
        ineligible_reason=payin_ineligible_reason(user, account),
        rules=rules,
        amount_kobo=amount_kobo,
        plan=plan,
        payin_limit_kobo=limits.limits_for(user).single_salary_payin_max_kobo,
    )


# ---------------------------------------------------------------------------
# FR-31: salary transactions across the platform
# ---------------------------------------------------------------------------


def _lagos_start(day: date) -> datetime:
    return datetime.combine(day, time(0), tzinfo=ZoneInfo(get_settings().timezone))


def list_salary_payments(
    db: Session,
    *,
    user_id: uuid.UUID | None,
    status: PaymentStatus | None,
    source: PaymentSource | None,
    date_from: date | None,
    date_to: date | None,
    q: str | None,
    limit: int,
    offset: int,
) -> tuple[list[tuple[SalaryPayment, str | None, str | None]], int]:
    """Rows of (payment, user email, split status). Newest first."""
    filters: list[Any] = []
    if user_id is not None:
        filters.append(SalaryPayment.user_id == user_id)
    if status is not None:
        filters.append(SalaryPayment.status == status.value)
    if source is not None:
        filters.append(SalaryPayment.source == source.value)
    if date_from is not None:
        filters.append(SalaryPayment.created_at >= _lagos_start(date_from))
    if date_to is not None:
        filters.append(SalaryPayment.created_at < _lagos_start(date_to + timedelta(days=1)))
    if q:
        needle = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{needle}%"
        filters.append(
            or_(
                SalaryPayment.reference.ilike(pattern, escape="\\"),
                SalaryPayment.provider_transaction_id.ilike(pattern, escape="\\"),
                User.email.ilike(pattern, escape="\\"),
            )
        )
    base = (
        select(SalaryPayment, User.email, SplitExecution.status)
        .join(User, User.id == SalaryPayment.user_id)
        .outerjoin(SplitExecution, SplitExecution.salary_payment_id == SalaryPayment.id)
        .where(*filters)
    )
    total = db.scalar(select(func.count()).select_from(base.subquery())) or 0
    rows = db.execute(
        base.order_by(SalaryPayment.created_at.desc(), SalaryPayment.id).limit(limit).offset(offset)
    ).all()
    return [(p, email, split_status) for p, email, split_status in rows], int(total)


@dataclass
class SalaryPaymentDetail:
    payment: SalaryPayment
    user: User
    admin: Admin | None
    execution: SplitExecution | None
    allocations: list[SplitAllocation]
    transfers: dict[uuid.UUID, Payout]


def salary_payment_detail(db: Session, payment_id: uuid.UUID) -> SalaryPaymentDetail:
    payment = db.get(SalaryPayment, payment_id)
    if payment is None:
        raise AppError("not_found", "Salary payment not found.", status_code=404)
    execution = splits.execution_for_payment(db, payment.id)
    allocations = splits.allocations_of(db, execution.id) if execution else []
    transfers = {
        p.split_allocation_id: p
        for p in db.scalars(select(Payout).where(Payout.split_allocation_id.in_([a.id for a in allocations]))).all()
    }
    user = db.get(User, payment.user_id)
    assert user is not None  # noqa: S101 - RESTRICT foreign key
    return SalaryPaymentDetail(
        payment=payment,
        user=user,
        admin=db.get(Admin, payment.admin_id) if payment.admin_id else None,
        execution=execution,
        allocations=allocations,
        transfers=transfers,
    )


# ---------------------------------------------------------------------------
# FR-33: admin profile
# ---------------------------------------------------------------------------


def update_admin_profile(db: Session, ctx: RequestContext, admin: Admin, changes: dict[str, Any]) -> Admin:
    changed: list[str] = []
    for name in ("first_name", "last_name"):
        if changes.get(name) is not None and changes[name] != getattr(admin, name):
            setattr(admin, name, changes[name])
            changed.append(name)
    if "phone" in changes:
        phone = normalize_phone(changes["phone"], "NG") if changes["phone"] else None
        if phone != admin.phone:
            admin.phone = phone
            changed.append("phone")
    if changed:
        # Field NAMES only in the audit log, never the values (no personal data in details).
        audit.record(
            db,
            ctx,
            "admin.profile_updated",
            actor_type="admin",
            actor_id=admin.id,
            target_type="admin",
            target_id=admin.id,
            details={"fields": changed},
        )
    db.commit()
    return admin
