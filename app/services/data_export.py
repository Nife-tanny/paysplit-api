"""User data export (Scope "Data & privacy: user data export"), stage 9.

Everything PaySplit holds about the user, in one JSON document they can download.

Safety:
- The user must type their password again. A stolen access token (15 minutes) alone can't
  download someone's whole financial history.
- Rate limited (3 an hour) and written to the audit log ("user.data_exported").
- Never included: the password hash, refresh-token hashes, BVN/NIN (PaySplit never stores them),
  Didit session links, internal ledger account ids of other parties.
- Account numbers ARE included unmasked: the user typed them and it's their own data (NDPR right
  of access). Everywhere else in the API they stay masked.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.core.security import verify_password
from app.models.audit_log import AuditLog
from app.models.auth_session import AuthSession
from app.models.beneficiary import Beneficiary
from app.models.kyc import KycVerification
from app.models.notification import Notification
from app.models.payout import Payout
from app.models.salary import SalaryAccount, SalaryPayment
from app.models.split import SplitAllocation, SplitExecution
from app.models.split_rule import SplitRule
from app.models.user import User
from app.models.wallet import Wallet
from app.services import audit, history, ledger, splits
from app.services.audit import RequestContext

FORMAT_VERSION = 1
PAGE = 500


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _all_transactions(db: Session, user_id: uuid.UUID) -> list[history.TxnView]:
    rows: list[history.TxnView] = []
    offset = 0
    while True:
        page, total = history.list_transactions(db, user_id, history.Filters(), limit=PAGE, offset=offset)
        rows.extend(page)
        offset += PAGE
        if offset >= total:
            return rows


def _txn(v: history.TxnView) -> dict[str, Any]:
    return {
        "id": str(v.id),
        "reference": v.reference,
        "type": v.type.value,
        "flow": v.flow.value,
        "status": v.status.value,
        "description": v.description,
        "amount_kobo": v.amount_kobo,
        "currency": v.currency,
        "created_at": _iso(v.created_at),
        "source": v.source.name,
        "destination": v.destination.name,
        "provider_reference": v.provider_reference,
    }


def export(db: Session, ctx: RequestContext, user: User, password: str) -> dict[str, Any]:
    if not verify_password(password, user.password_hash):
        raise AppError("password_incorrect", "Your password is incorrect.", status_code=403)
    uid = user.id

    def rows(model: Any, *where: Any) -> list[Any]:
        return list(db.scalars(select(model).where(*where).order_by(model.created_at)).all())

    wallets = rows(Wallet, Wallet.user_id == uid)
    wallet_balances = {}
    for wallet in wallets:
        account = ledger.get_wallet_account(db, wallet.id)
        wallet_balances[wallet.id] = ledger.balance(db, account.id)
    account = db.scalars(select(SalaryAccount).where(SalaryAccount.user_id == uid)).one_or_none()
    executions = rows(SplitExecution, SplitExecution.user_id == uid)
    allocations = rows(SplitAllocation, SplitAllocation.user_id == uid)
    by_execution: dict[uuid.UUID, list[SplitAllocation]] = {}
    for allocation in allocations:
        by_execution.setdefault(allocation.execution_id, []).append(allocation)

    document = {
        "format_version": FORMAT_VERSION,
        "generated_at": _iso(datetime.now().astimezone()),
        "currency_note": "All amounts are whole kobo (1 NGN = 100 kobo).",
        "profile": {
            "id": str(uid),
            "email": user.email,
            "first_name": user.first_name,
            "last_name": user.last_name,
            "country": user.country,
            "phone": user.phone_e164,
            "created_at": _iso(user.created_at),
            "email_verified_at": _iso(user.email_verified_at),
            "kyc_status": user.kyc_status,
            "kyc_approved_at": _iso(user.kyc_approved_at),
            "expected_salary_day": user.expected_salary_day,
            "last_login_at": _iso(user.last_login_at),
        },
        "identity_verifications": [
            {
                "provider": v.provider,
                "state": v.state,
                "requested_id_type": v.requested_id_type,
                "decline_reason": v.decline_reason,
                "created_at": _iso(v.created_at),
                "decided_at": _iso(v.decided_at),
                "note": "PaySplit never stores your BVN or NIN.",
            }
            for v in rows(KycVerification, KycVerification.user_id == uid)
        ],
        "salary_account": None
        if account is None
        else {
            "status": account.status,
            "bank_name": account.bank_name,
            "account_number": account.account_number,
            "account_name": account.account_name,
            "provider": account.provider,
            "identity_type_used": account.identity_type,
            "activated_at": _iso(account.activated_at),
        },
        "salary_balance_kobo": splits.salary_balance(db, uid),
        "wallets": [
            {
                "id": str(w.id),
                "name": w.name,
                "category": w.category,
                "balance_kobo": wallet_balances[w.id],
                "created_at": _iso(w.created_at),
                "deleted_at": _iso(w.deleted_at),
            }
            for w in wallets
        ],
        "beneficiaries": [
            {
                "id": str(b.id),
                "name": b.name,
                "category": b.category,
                "bank_code": b.bank_code,
                "bank_name": b.bank_name,
                "account_number": b.account_number,
                "account_name": b.account_name,
                "name_status": b.name_status,
                "created_at": _iso(b.created_at),
                "deleted_at": _iso(b.deleted_at),
            }
            for b in rows(Beneficiary, Beneficiary.user_id == uid)
        ],
        "split_rules": [
            {
                "id": str(r.id),
                "name": r.name,
                "destination_type": r.destination_type,
                "allocation_type": r.allocation_type,
                "fixed_amount_kobo": r.fixed_amount_kobo,
                "percentage_bps": r.percentage_bps,
                "priority": r.priority,
                "status": r.status,
                "created_at": _iso(r.created_at),
                "deleted_at": _iso(r.deleted_at),
            }
            for r in rows(SplitRule, SplitRule.user_id == uid)
        ],
        "salary_payments": [
            {
                "id": str(p.id),
                "source": p.source,
                "status": p.status,
                "amount_kobo": p.amount_kobo,
                "provider_transaction_id": p.provider_transaction_id,
                "created_at": _iso(p.created_at),
                "confirmed_at": _iso(p.confirmed_at),
            }
            for p in rows(SalaryPayment, SalaryPayment.user_id == uid)
        ],
        "split_executions": [
            {
                "id": str(e.id),
                "trigger": e.trigger,
                "status": e.status,
                "base_amount_kobo": e.base_amount_kobo,
                "available_kobo": e.available_kobo,
                "allocated_to_wallets_kobo": e.allocated_to_wallets_kobo,
                "allocated_to_beneficiaries_kobo": e.allocated_to_beneficiaries_kobo,
                "created_at": _iso(e.created_at),
                "allocations": [
                    {
                        "destination": a.destination_name,
                        "destination_type": a.destination_type,
                        "priority": a.priority,
                        "requested_kobo": a.requested_kobo,
                        "allocated_kobo": a.allocated_kobo,
                        "status": a.status,
                        "skip_reason": a.skip_reason,
                    }
                    for a in sorted(by_execution.get(e.id, []), key=lambda a: a.position)
                ],
            }
            for e in executions
        ],
        "transfers": [
            {
                "id": str(p.id),
                "beneficiary": p.destination_name,
                "bank_name": p.bank_name,
                "account_number": p.account_number,
                "amount_kobo": p.amount_kobo,
                "status": p.status,
                "attempts": p.attempt_count,
                "reference": p.reference,
                "created_at": _iso(p.created_at),
                "completed_at": _iso(p.completed_at),
            }
            for p in rows(Payout, Payout.user_id == uid)
        ],
        "transactions": [_txn(v) for v in _all_transactions(db, uid)],
        "notifications": [
            {"kind": n.kind, "title": n.title, "body": n.body, "created_at": _iso(n.created_at)}
            for n in rows(Notification, Notification.user_id == uid)
        ],
        "sessions": [
            {
                "created_at": _iso(s.created_at),
                "last_used_at": _iso(s.last_used_at),
                "ip_address": s.ip_address,
                "user_agent": s.user_agent,
                "revoked_at": _iso(s.revoked_at),
            }
            for s in rows(AuthSession, AuthSession.user_id == uid)
        ],
        "activity_log": [
            {"action": a.action, "created_at": _iso(a.created_at), "ip_address": a.ip_address}
            for a in db.scalars(
                select(AuditLog)
                .where(AuditLog.actor_type == "user", AuditLog.actor_id == uid)
                .order_by(AuditLog.created_at)
            ).all()
        ],
    }
    audit.record(db, ctx, "user.data_exported", actor_type="user", actor_id=uid, target_type="user", target_id=uid)
    db.commit()
    return document
