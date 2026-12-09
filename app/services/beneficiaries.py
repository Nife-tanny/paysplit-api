"""Beneficiary business rules (FR-12, FR-13).

- Allowed before KYC approval (FR-06): saving a beneficiary is configuration and
  never starts a transfer.
- Every lookup filters by the caller's user id: someone else's beneficiary is a 404.
- One user can't save the same bank account twice (unique index), so the
  "one split rule per beneficiary" rule can't be dodged with a duplicate.
- Changing the bank or account number is a CRITICAL change: the name is checked
  again, and it is refused while an active split rule pays this beneficiary (pause
  the rule first). That stops a stolen session from silently redirecting salary.
- "Deleting" archives the row. It is refused while a split rule still points here,
  and history (transfers in stage 7) keeps pointing at the archived row.
"""

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.db.base import utcnow
from app.models.beneficiary import Beneficiary, BeneficiaryCategory
from app.models.split_rule import RuleStatus, SplitRule
from app.models.user import User
from app.providers.types import Bank
from app.services import audit
from app.services.account_names import NameCheck
from app.services.audit import RequestContext

MAX_ACTIVE_BENEFICIARIES = 50
ACCOUNT_INDEX = "uq_beneficiaries_user_active_account"


def _not_found() -> AppError:
    return AppError("not_found", "Beneficiary not found.", status_code=404)


def _duplicate() -> AppError:
    return AppError("beneficiary_exists", "You already saved a beneficiary with this bank account.", status_code=409)


@dataclass
class BeneficiaryView:
    beneficiary: Beneficiary
    split_rule: SplitRule | None


def _audit(db: Session, ctx: RequestContext, action: str, user_id: uuid.UUID, target: uuid.UUID, **details: Any):
    audit.record(
        db,
        ctx,
        action,
        actor_type="user",
        actor_id=user_id,
        target_type="beneficiary",
        target_id=target,
        details=details,
    )


def _account_in_use(
    db: Session, user_id: uuid.UUID, bank_code: str, account_number: str, exclude: uuid.UUID | None = None
) -> bool:
    query = select(Beneficiary.id).where(
        Beneficiary.user_id == user_id,
        Beneficiary.deleted_at.is_(None),
        Beneficiary.bank_code == bank_code,
        Beneficiary.account_number == account_number,
    )
    if exclude is not None:
        query = query.where(Beneficiary.id != exclude)
    return db.scalar(query) is not None


def _commit_or_duplicate(db: Session) -> None:
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if ACCOUNT_INDEX in str(exc.orig):
            raise _duplicate() from exc
        raise


def rule_for(db: Session, beneficiary_id: uuid.UUID) -> SplitRule | None:
    return db.scalars(
        select(SplitRule).where(SplitRule.beneficiary_id == beneficiary_id, SplitRule.deleted_at.is_(None))
    ).one_or_none()


def check_can_add(db: Session, user_id: uuid.UUID, bank_code: str, account_number: str) -> None:
    """Cheap checks BEFORE spending a provider lookup on an account we'd refuse anyway."""
    active = (
        db.scalar(select(func.count()).where(Beneficiary.user_id == user_id, Beneficiary.deleted_at.is_(None))) or 0
    )
    if active >= MAX_ACTIVE_BENEFICIARIES:
        raise AppError(
            "beneficiary_limit_reached",
            f"You can have at most {MAX_ACTIVE_BENEFICIARIES} beneficiaries.",
            status_code=409,
        )
    if _account_in_use(db, user_id, bank_code, account_number):
        raise _duplicate()


def _apply_name(beneficiary: Beneficiary, check: NameCheck) -> None:
    beneficiary.name_status = check.status.value
    beneficiary.account_name = check.account_name
    beneficiary.name_provider = check.provider
    beneficiary.name_verified_at = utcnow() if check.verified else None


def create_beneficiary(
    db: Session,
    ctx: RequestContext,
    user_id: uuid.UUID,
    *,
    name: str,
    category: BeneficiaryCategory,
    bank: Bank,
    account_number: str,
    narration: str | None,
    name_check: NameCheck,
) -> BeneficiaryView:
    # Lock the user's row so two simultaneous requests can't both pass the count check.
    db.execute(select(User.id).where(User.id == user_id).with_for_update())
    check_can_add(db, user_id, bank.code, account_number)

    beneficiary = Beneficiary(
        user_id=user_id,
        name=name,
        category=category.value,
        bank_code=bank.code,
        bank_name=bank.name,
        account_number=account_number,
        narration=narration,
    )
    _apply_name(beneficiary, name_check)
    db.add(beneficiary)
    db.flush()
    _audit(
        db,
        ctx,
        "beneficiary.created",
        user_id,
        beneficiary.id,
        category=beneficiary.category,
        bank_code=bank.code,
        name_status=beneficiary.name_status,
    )
    _commit_or_duplicate(db)
    return BeneficiaryView(beneficiary, None)


def _get_owned(db: Session, user_id: uuid.UUID, beneficiary_id: uuid.UUID) -> Beneficiary:
    beneficiary = db.scalars(
        select(Beneficiary).where(Beneficiary.id == beneficiary_id, Beneficiary.user_id == user_id)
    ).one_or_none()
    if beneficiary is None:
        raise _not_found()
    return beneficiary


def get_beneficiary(db: Session, user_id: uuid.UUID, beneficiary_id: uuid.UUID) -> BeneficiaryView:
    beneficiary = _get_owned(db, user_id, beneficiary_id)
    return BeneficiaryView(beneficiary, rule_for(db, beneficiary.id))


def get_for_account_change(db: Session, user_id: uuid.UUID, beneficiary_id: uuid.UUID) -> Beneficiary:
    """Checks for a bank/account change that don't need the provider (run BEFORE the name lookup)."""
    beneficiary = _get_owned(db, user_id, beneficiary_id)
    if beneficiary.is_deleted:
        raise AppError("beneficiary_deleted", "A deleted beneficiary can't be edited.", status_code=409)
    rule = rule_for(db, beneficiary.id)
    if rule is not None and rule.status == RuleStatus.ACTIVE.value:
        raise AppError(
            "rule_active",
            "An active split rule pays this beneficiary. Pause the rule before changing the bank account.",
            status_code=409,
            details={"split_rule_id": str(rule.id)},
        )
    return beneficiary


def list_beneficiaries(
    db: Session,
    user_id: uuid.UUID,
    *,
    category: BeneficiaryCategory | None,
    include_deleted: bool,
    limit: int,
    offset: int,
) -> tuple[list[BeneficiaryView], int]:
    filters = [Beneficiary.user_id == user_id]
    if category is not None:
        filters.append(Beneficiary.category == category.value)
    if not include_deleted:
        filters.append(Beneficiary.deleted_at.is_(None))
    total = db.scalar(select(func.count()).select_from(Beneficiary).where(*filters)) or 0
    rows = db.execute(
        select(Beneficiary, SplitRule)
        .outerjoin(SplitRule, (SplitRule.beneficiary_id == Beneficiary.id) & SplitRule.deleted_at.is_(None))
        .where(*filters)
        .order_by(Beneficiary.created_at, Beneficiary.id)
        .limit(limit)
        .offset(offset)
    ).all()
    return [BeneficiaryView(b, rule) for b, rule in rows], int(total)


def update_details(
    db: Session, ctx: RequestContext, user_id: uuid.UUID, beneficiary_id: uuid.UUID, changes: dict[str, Any]
) -> BeneficiaryView:
    """Non-critical fields: name, category, narration. `changes` holds only what the client sent."""
    beneficiary = _get_owned(db, user_id, beneficiary_id)
    if beneficiary.is_deleted:
        raise AppError("beneficiary_deleted", "A deleted beneficiary can't be edited.", status_code=409)
    changed = []
    for field in ("name", "category", "narration"):
        if field not in changes:
            continue
        value = changes[field]
        if value is None and field != "narration":
            continue  # name and category are required: null means "leave as is"
        value = value.value if isinstance(value, BeneficiaryCategory) else value
        if getattr(beneficiary, field) != value:
            setattr(beneficiary, field, value)
            changed.append(field)
    if changed:
        _audit(db, ctx, "beneficiary.updated", user_id, beneficiary.id, fields=sorted(changed))
        db.commit()
    return get_beneficiary(db, user_id, beneficiary_id)


def change_account(
    db: Session,
    ctx: RequestContext,
    user_id: uuid.UUID,
    beneficiary_id: uuid.UUID,
    *,
    bank: Bank,
    account_number: str,
    name_check: NameCheck,
) -> BeneficiaryView:
    """Critical change (FR-12: revalidated). The caller already ran the name check for the NEW account."""
    db.execute(select(User.id).where(User.id == user_id).with_for_update())
    beneficiary = get_for_account_change(db, user_id, beneficiary_id)  # re-checked under the lock
    if (beneficiary.bank_code, beneficiary.account_number) == (bank.code, account_number):
        db.rollback()
        return get_beneficiary(db, user_id, beneficiary_id)
    if _account_in_use(db, user_id, bank.code, account_number, exclude=beneficiary.id):
        raise _duplicate()
    old_bank = beneficiary.bank_code
    beneficiary.bank_code, beneficiary.bank_name, beneficiary.account_number = bank.code, bank.name, account_number
    _apply_name(beneficiary, name_check)
    _audit(
        db,
        ctx,
        "beneficiary.account_changed",
        user_id,
        beneficiary.id,
        old_bank_code=old_bank,
        new_bank_code=bank.code,
        name_status=beneficiary.name_status,
    )
    _commit_or_duplicate(db)
    return get_beneficiary(db, user_id, beneficiary_id)


def record_name_check(
    db: Session, ctx: RequestContext, user_id: uuid.UUID, beneficiary_id: uuid.UUID, name_check: NameCheck
) -> BeneficiaryView:
    """Save the result of POST /verify-name. A verified name is never downgraded by a later outage."""
    beneficiary = _get_owned(db, user_id, beneficiary_id)
    if name_check.verified and not beneficiary.is_name_verified:
        _apply_name(beneficiary, name_check)
        _audit(db, ctx, "beneficiary.name_verified", user_id, beneficiary.id, provider=name_check.provider)
        db.commit()
    return get_beneficiary(db, user_id, beneficiary_id)


def delete_beneficiary(db: Session, ctx: RequestContext, user_id: uuid.UUID, beneficiary_id: uuid.UUID) -> None:
    db.execute(select(User.id).where(User.id == user_id).with_for_update())
    beneficiary = _get_owned(db, user_id, beneficiary_id)
    if beneficiary.is_deleted:
        db.rollback()
        return  # deleting twice has the same result as deleting once
    rule = rule_for(db, beneficiary.id)
    if rule is not None:
        db.rollback()
        raise AppError(
            "destination_has_rule",
            "A split rule still sends money to this beneficiary. Delete the rule first.",
            status_code=409,
            details={"split_rule_id": str(rule.id)},
        )
    beneficiary.deleted_at = utcnow()
    _audit(db, ctx, "beneficiary.deleted", user_id, beneficiary.id)
    db.commit()
