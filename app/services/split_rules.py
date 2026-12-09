"""Split rule business rules (FR-14 to FR-17). The engine that RUNS rules is stage 6.

Life of a rule:  draft --activate--> active --pause--> paused --resume--> active
                 any state --delete--> archived (deleted_at set, history kept)

- Drafts are allowed before KYC approval (FR-06); activating and resuming are not.
  The API checks with `require_eligible(ACTIVATE_SPLIT_RULE)` and this module checks
  again (`ensure_allowed`), so a future caller can't forget.
- One rule per wallet and per beneficiary (FR-14). Checked here for a friendly error
  that names the existing rule, and by a partial unique index for races.
- The destination can't change after creation: to pay somewhere else, delete the rule
  and create a new one for that destination. Allocation, priority and name can change.
- Active percentage rules may not add up to more than 100% (our own guard: a set of
  rules that asks for 130% of every salary is a mistake, not a plan). Fixed rules
  can't be checked in advance because the salary amount isn't known; the engine
  skips any rule the remaining money can't fully fund (FR-19).
- A rule shows WHY it can't run (FR-17 "not misleadingly displayed as operational"):
  KYC not approved, destination archived, beneficiary name not verified.
"""

import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.db.base import utcnow
from app.models.beneficiary import Beneficiary
from app.models.split_rule import FULL_PERCENT_BPS, AllocationType, DestinationType, RuleStatus, SplitRule
from app.models.user import User
from app.models.wallet import Wallet
from app.services import audit
from app.services.audit import RequestContext
from app.services.eligibility import RestrictedAction, blocker_for, ensure_allowed

MAX_RULES = 30
RULE_INDEXES = ("uq_split_rules_wallet", "uq_split_rules_beneficiary")

Destination = Wallet | Beneficiary


@dataclass(frozen=True)
class RuleBlocker:
    code: str
    message: str


@dataclass
class RuleView:
    rule: SplitRule
    destination: Destination
    blockers: list[RuleBlocker] = field(default_factory=list)

    @property
    def operational(self) -> bool:
        """True only if the rule is active AND nothing stops it from running."""
        return self.rule.status == RuleStatus.ACTIVE.value and not self.rule.is_deleted and not self.blockers


@dataclass(frozen=True)
class RulesSummary:
    active_count: int
    active_percentage_bps: int  # sum of active percentage rules (10000 = 100%)
    active_fixed_kobo: int  # sum of active fixed rules


def _not_found() -> AppError:
    return AppError("not_found", "Split rule not found.", status_code=404)


def _audit(db: Session, ctx: RequestContext, action: str, user_id: uuid.UUID, rule_id: uuid.UUID, **details: Any):
    audit.record(
        db,
        ctx,
        action,
        actor_type="user",
        actor_id=user_id,
        target_type="split_rule",
        target_id=rule_id,
        details=details,
    )


def _lock_user(db: Session, user_id: uuid.UUID) -> None:
    """Serialise rule changes per user, so percentage totals and counts stay exact under concurrency."""
    db.execute(select(User.id).where(User.id == user_id).with_for_update())


# --- Destinations ---------------------------------------------------------


def _load_destination(db: Session, user_id: uuid.UUID, kind: DestinationType, destination_id: uuid.UUID) -> Destination:
    model = Wallet if kind is DestinationType.WALLET else Beneficiary
    destination = db.scalars(select(model).where(model.id == destination_id, model.user_id == user_id)).one_or_none()
    if destination is None:
        raise AppError("destination_not_found", f"{kind.value.capitalize()} not found.", status_code=404)
    return destination


def _destination_of(db: Session, rule: SplitRule) -> Destination:
    model = Wallet if rule.destination_type == DestinationType.WALLET.value else Beneficiary
    destination = db.get(model, rule.destination_id)
    assert destination is not None  # noqa: S101 - foreign key guarantees it
    return destination


def rule_for_destination(db: Session, kind: DestinationType, destination_id: uuid.UUID) -> SplitRule | None:
    column = SplitRule.wallet_id if kind is DestinationType.WALLET else SplitRule.beneficiary_id
    return db.scalars(select(SplitRule).where(column == destination_id, SplitRule.deleted_at.is_(None))).one_or_none()


def _destination_problems(destination: Destination) -> list[RuleBlocker]:
    problems = []
    if destination.is_deleted:
        problems.append(RuleBlocker("destination_deleted", "The destination was deleted."))
    if isinstance(destination, Beneficiary) and not destination.is_name_verified:
        problems.append(
            RuleBlocker(
                "beneficiary_name_unverified",
                "The beneficiary's account name isn't verified yet. Retry: POST /v1/beneficiaries/{id}/verify-name.",
            )
        )
    return problems


def _blockers(user: User, destination: Destination) -> list[RuleBlocker]:
    found = []
    kyc = blocker_for(user)
    if kyc is not None:
        found.append(RuleBlocker(kyc.code, kyc.message))
    return found + _destination_problems(destination)


def _view(db: Session, user: User, rule: SplitRule) -> RuleView:
    destination = _destination_of(db, rule)
    return RuleView(rule, destination, _blockers(user, destination))


# --- Validation helpers ---------------------------------------------------


def _allocation(
    allocation_type: AllocationType, fixed_amount_kobo: int | None, percentage_bps: int | None
) -> tuple[int | None, int | None]:
    """Return (fixed_amount_kobo, percentage_bps) with exactly one set, matching the type."""
    if allocation_type is AllocationType.FIXED:
        if fixed_amount_kobo is None:
            raise AppError("allocation_value_required", "A fixed rule needs fixed_amount_kobo.", status_code=422)
        return fixed_amount_kobo, None
    if percentage_bps is None:
        raise AppError("allocation_value_required", "A percentage rule needs percentage_bps.", status_code=422)
    return None, percentage_bps


def _check_percentage_total(db: Session, user_id: uuid.UUID, rule: SplitRule) -> None:
    """Active percentage rules (counting `rule` as active) must not exceed 100%."""
    if rule.allocation_type != AllocationType.PERCENTAGE.value:
        return
    others = db.scalar(
        select(func.coalesce(func.sum(SplitRule.percentage_bps), 0)).where(
            SplitRule.user_id == user_id,
            SplitRule.status == RuleStatus.ACTIVE.value,
            SplitRule.deleted_at.is_(None),
            SplitRule.allocation_type == AllocationType.PERCENTAGE.value,
            SplitRule.id != rule.id,
        )
    )
    total = int(others or 0) + (rule.percentage_bps or 0)
    if total > FULL_PERCENT_BPS:
        raise AppError(
            "percentage_total_exceeded",
            "Your active percentage rules would add up to more than 100% of your salary.",
            status_code=409,
            details={"active_total_bps": int(others or 0), "this_rule_bps": rule.percentage_bps},
        )


def _commit_or_destination_taken(db: Session) -> None:
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if any(name in str(exc.orig) for name in RULE_INDEXES):
            raise AppError(
                "destination_has_rule", "This destination already has a split rule.", status_code=409
            ) from exc
        raise


def _ensure_can_run(db: Session, user: User, rule: SplitRule) -> None:
    """Checks shared by activate and resume."""
    ensure_allowed(user, RestrictedAction.ACTIVATE_SPLIT_RULE)
    problems = _destination_problems(_destination_of(db, rule))
    if problems:
        raise AppError(problems[0].code, problems[0].message, status_code=409)
    _check_percentage_total(db, user.id, rule)


# --- Operations -----------------------------------------------------------


def create_rule(
    db: Session,
    ctx: RequestContext,
    user: User,
    *,
    name: str,
    destination_type: DestinationType,
    destination_id: uuid.UUID,
    allocation_type: AllocationType,
    fixed_amount_kobo: int | None,
    percentage_bps: int | None,
    priority: int,
) -> RuleView:
    """Saves a DRAFT. Never moves money (FR-16) and needs no KYC (FR-06)."""
    fixed, percent = _allocation(allocation_type, fixed_amount_kobo, percentage_bps)
    _lock_user(db, user.id)
    destination = _load_destination(db, user.id, destination_type, destination_id)
    if destination.is_deleted:
        raise AppError("destination_deleted", "This destination was deleted.", status_code=409)
    existing = rule_for_destination(db, destination_type, destination_id)
    if existing is not None:
        # FR-14: direct the user to reconfigure the existing rule instead.
        raise AppError(
            "destination_has_rule",
            "This destination already has a split rule. Edit that rule instead.",
            status_code=409,
            details={"split_rule_id": str(existing.id)},
        )
    count = db.scalar(select(func.count()).where(SplitRule.user_id == user.id, SplitRule.deleted_at.is_(None))) or 0
    if count >= MAX_RULES:
        raise AppError("rule_limit_reached", f"You can have at most {MAX_RULES} split rules.", status_code=409)

    rule = SplitRule(
        user_id=user.id,
        name=name,
        destination_type=destination_type.value,
        wallet_id=destination_id if destination_type is DestinationType.WALLET else None,
        beneficiary_id=destination_id if destination_type is DestinationType.BENEFICIARY else None,
        allocation_type=allocation_type.value,
        fixed_amount_kobo=fixed,
        percentage_bps=percent,
        priority=priority,
        status=RuleStatus.DRAFT.value,
    )
    db.add(rule)
    db.flush()
    _audit(
        db,
        ctx,
        "split_rule.created",
        user.id,
        rule.id,
        destination_type=destination_type.value,
        allocation_type=allocation_type.value,
        priority=priority,
    )
    _commit_or_destination_taken(db)
    return _view(db, user, rule)


def _get_owned(db: Session, user_id: uuid.UUID, rule_id: uuid.UUID) -> SplitRule:
    rule = db.scalars(select(SplitRule).where(SplitRule.id == rule_id, SplitRule.user_id == user_id)).one_or_none()
    if rule is None:
        raise _not_found()
    return rule


def _get_editable(db: Session, user_id: uuid.UUID, rule_id: uuid.UUID) -> SplitRule:
    rule = _get_owned(db, user_id, rule_id)
    if rule.is_deleted:
        raise AppError("rule_deleted", "This split rule was deleted.", status_code=409)
    return rule


def get_rule(db: Session, user: User, rule_id: uuid.UUID) -> RuleView:
    return _view(db, user, _get_owned(db, user.id, rule_id))


def list_rules(
    db: Session,
    user: User,
    *,
    status: RuleStatus | None,
    include_deleted: bool,
    limit: int,
    offset: int,
) -> tuple[list[RuleView], int, RulesSummary]:
    """Rules in EXECUTION order (FR-15): priority 1 first, ties broken by the older rule."""
    filters = [SplitRule.user_id == user.id]
    if status is not None:
        filters.append(SplitRule.status == status.value)
    if not include_deleted:
        filters.append(SplitRule.deleted_at.is_(None))
    total = db.scalar(select(func.count()).select_from(SplitRule).where(*filters)) or 0
    rules = db.scalars(
        select(SplitRule)
        .where(*filters)
        .order_by(SplitRule.priority, SplitRule.created_at, SplitRule.id)
        .limit(limit)
        .offset(offset)
    ).all()
    return [_view(db, user, rule) for rule in rules], int(total), summary(db, user.id)


def summary(db: Session, user_id: uuid.UUID) -> RulesSummary:
    count, percent, fixed = db.execute(
        select(
            func.count(),
            func.coalesce(func.sum(SplitRule.percentage_bps), 0),
            func.coalesce(func.sum(SplitRule.fixed_amount_kobo), 0),
        ).where(
            SplitRule.user_id == user_id, SplitRule.status == RuleStatus.ACTIVE.value, SplitRule.deleted_at.is_(None)
        )
    ).one()
    return RulesSummary(int(count), int(percent), int(fixed))


def update_rule(db: Session, ctx: RequestContext, user: User, rule_id: uuid.UUID, changes: dict[str, Any]) -> RuleView:
    """Edit name, allocation or priority. `changes` holds only the fields the client sent."""
    _lock_user(db, user.id)
    rule = _get_editable(db, user.id, rule_id)
    changed: list[str] = []

    if changes.get("name") is not None and changes["name"] != rule.name:
        rule.name = changes["name"]
        changed.append("name")
    if changes.get("priority") is not None and changes["priority"] != rule.priority:
        rule.priority = changes["priority"]
        changed.append("priority")

    if any(changes.get(key) is not None for key in ("allocation_type", "fixed_amount_kobo", "percentage_bps")):
        new_type = AllocationType(changes.get("allocation_type") or rule.allocation_type)
        wrong_field = "percentage_bps" if new_type is AllocationType.FIXED else "fixed_amount_kobo"
        if changes.get(wrong_field) is not None:
            raise AppError(
                "allocation_mismatch", f"{wrong_field} doesn't apply to a {new_type.value} rule.", status_code=422
            )
        same_type = new_type.value == rule.allocation_type
        fixed, percent = _allocation(
            new_type,
            changes.get("fixed_amount_kobo") or (rule.fixed_amount_kobo if same_type else None),
            changes.get("percentage_bps") or (rule.percentage_bps if same_type else None),
        )
        if (new_type.value, fixed, percent) != (rule.allocation_type, rule.fixed_amount_kobo, rule.percentage_bps):
            rule.allocation_type, rule.fixed_amount_kobo, rule.percentage_bps = new_type.value, fixed, percent
            changed.append("allocation")

    if not changed:
        db.rollback()
        return _view(db, user, rule)
    if rule.status == RuleStatus.ACTIVE.value:
        _check_percentage_total(db, user.id, rule)  # an active rule's new percentage must still fit
    _audit(db, ctx, "split_rule.updated", user.id, rule.id, fields=sorted(changed), status=rule.status)
    db.commit()
    return _view(db, user, rule)


def activate_rule(db: Session, ctx: RequestContext, user: User, rule_id: uuid.UUID) -> RuleView:
    """draft -> active, after the user explicitly confirmed (FR-16). Activating twice is harmless."""
    _lock_user(db, user.id)
    rule = _get_editable(db, user.id, rule_id)
    if rule.status == RuleStatus.ACTIVE.value:
        db.rollback()
        return _view(db, user, rule)
    if rule.status == RuleStatus.PAUSED.value:
        raise AppError("rule_paused", "This rule is paused. Resume it instead.", status_code=409)
    _ensure_can_run(db, user, rule)
    rule.status, rule.activated_at, rule.paused_at = RuleStatus.ACTIVE.value, utcnow(), None
    _audit(db, ctx, "split_rule.activated", user.id, rule.id)
    db.commit()
    return _view(db, user, rule)


def pause_rule(db: Session, ctx: RequestContext, user: User, rule_id: uuid.UUID) -> RuleView:
    """active -> paused. Allowed without KYC: stopping money is always allowed."""
    _lock_user(db, user.id)
    rule = _get_editable(db, user.id, rule_id)
    if rule.status == RuleStatus.PAUSED.value:
        db.rollback()
        return _view(db, user, rule)
    if rule.status != RuleStatus.ACTIVE.value:
        raise AppError("rule_not_active", "Only an active rule can be paused.", status_code=409)
    rule.status, rule.paused_at = RuleStatus.PAUSED.value, utcnow()
    _audit(db, ctx, "split_rule.paused", user.id, rule.id)
    db.commit()
    return _view(db, user, rule)


def resume_rule(db: Session, ctx: RequestContext, user: User, rule_id: uuid.UUID) -> RuleView:
    """paused -> active. Same checks as activation (KYC, destination, 100% cap)."""
    _lock_user(db, user.id)
    rule = _get_editable(db, user.id, rule_id)
    if rule.status == RuleStatus.ACTIVE.value:
        db.rollback()
        return _view(db, user, rule)
    if rule.status != RuleStatus.PAUSED.value:
        raise AppError("rule_not_paused", "Only a paused rule can be resumed. Activate a draft instead.", 409)
    _ensure_can_run(db, user, rule)
    rule.status, rule.paused_at = RuleStatus.ACTIVE.value, None
    _audit(db, ctx, "split_rule.resumed", user.id, rule.id)
    db.commit()
    return _view(db, user, rule)


def delete_rule(db: Session, ctx: RequestContext, user: User, rule_id: uuid.UUID) -> None:
    """Archive the rule. Past split executions keep pointing at it (FR-17, FR-20)."""
    _lock_user(db, user.id)
    rule = _get_owned(db, user.id, rule_id)
    if rule.is_deleted:
        db.rollback()
        return
    rule.deleted_at = utcnow()
    _audit(db, ctx, "split_rule.deleted", user.id, rule.id, status=rule.status)
    db.commit()


def active_rules_in_order(db: Session, user_id: uuid.UUID) -> list[SplitRule]:
    """What the split engine (stage 6) runs: active, not deleted, priority 1..10, oldest first on ties."""
    return list(
        db.scalars(
            select(SplitRule)
            .where(
                SplitRule.user_id == user_id,
                SplitRule.status == RuleStatus.ACTIVE.value,
                SplitRule.deleted_at.is_(None),
            )
            .order_by(SplitRule.priority, SplitRule.created_at, SplitRule.id)
        ).all()
    )
