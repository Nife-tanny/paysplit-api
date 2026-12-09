"""Shapes for transaction history, receipts, statements, dashboard and data export (stage 9)."""

import uuid
from datetime import date, datetime
from typing import Any

from pydantic import BaseModel, Field

from app.schemas.common import Money, Pagination
from app.schemas.salary import SalaryAccountResponse
from app.schemas.splits import ExecutionSummary
from app.schemas.wallets import WalletSummary
from app.services.history import Flow, Party, Statement, TxnStatus, TxnType, TxnView

STATUS_LABELS = {
    TxnStatus.SUCCESSFUL: "Successful",
    TxnStatus.PENDING: "Pending — waiting for confirmation",
    TxnStatus.RETRYING: "Retrying — an attempt failed, another is scheduled",
    TxnStatus.FAILED: "Failed — money returned to your salary account",
}


class PartyResponse(BaseModel):
    kind: str = Field(description="salary_account, wallet, beneficiary or external")
    name: str
    id: uuid.UUID | None
    detail: str | None = Field(description="e.g. bank and MASKED account number, or 'deleted' for a deleted wallet.")

    @classmethod
    def of(cls, party: Party) -> "PartyResponse":
        return cls(kind=party.kind, name=party.name, id=party.id, detail=party.detail)


class TransactionSummary(BaseModel):
    id: uuid.UUID
    reference: str = Field(description="PaySplit's unique reference (the ledger transaction reference).")
    type: TxnType
    flow: Flow = Field(
        description="in = new money, out = left PaySplit, internal = between your salary account and wallets."
    )
    status: TxnStatus
    status_label: str
    description: str
    amount: Money
    source: PartyResponse
    destination: PartyResponse
    created_at: datetime
    receipt_available: bool

    @staticmethod
    def fields_of(v: TxnView) -> dict[str, Any]:
        return {
            "id": v.id,
            "reference": v.reference,
            "type": v.type,
            "flow": v.flow,
            "status": v.status,
            "status_label": STATUS_LABELS[v.status],
            "description": v.description,
            "amount": Money.of(v.amount_kobo, v.currency),
            "source": PartyResponse.of(v.source),
            "destination": PartyResponse.of(v.destination),
            "created_at": v.created_at,
            "receipt_available": v.receipt_available,
        }


class TransactionDetail(TransactionSummary):
    split_execution_id: uuid.UUID | None
    split_rule_id: uuid.UUID | None
    salary_payment_id: uuid.UUID | None
    payout_id: uuid.UUID | None
    reverses_transaction_id: uuid.UUID | None
    provider_reference: str | None = Field(description="The payment provider's id for this payment, where available.")
    fee: Money = Field(description="Fee charged to you. PaySplit pays provider fees, so this is ₦0.00.")
    fee_paid_by_paysplit: Money
    failure_reason: str | None
    next_step: str | None = Field(description="What happens next or what you can do (failed, pending, retrying).")
    extra: dict[str, Any]

    @classmethod
    def of(cls, v: TxnView) -> "TransactionDetail":
        return cls(
            **TransactionSummary.fields_of(v),
            split_execution_id=v.split_execution_id,
            split_rule_id=v.split_rule_id,
            salary_payment_id=v.salary_payment_id,
            payout_id=v.payout_id,
            reverses_transaction_id=v.reverses_transaction_id,
            provider_reference=v.provider_reference,
            fee=Money.of(v.fee_kobo, v.currency),
            fee_paid_by_paysplit=Money.of(v.fee_paid_by_paysplit_kobo, v.currency),
            failure_reason=v.failure_reason,
            next_step=v.next_step,
            extra=v.extra,
        )


class TransactionListResponse(BaseModel):
    data: list[TransactionSummary]
    pagination: Pagination


class ReceiptResponse(BaseModel):
    receipt_number: str
    transaction_id: uuid.UUID
    reference: str
    status: TxnStatus
    amount: Money
    fee: Money
    date: datetime
    source: PartyResponse
    destination: PartyResponse
    description: str
    provider_reference: str | None
    test_payin: bool = Field(description="True for an admin sandbox pay-in (never a live salary, FR-32).")
    pdf_url: str


class StatementLineResponse(BaseModel):
    transaction: TransactionSummary
    money_in: Money
    money_out: Money
    balance: Money


class StatementResponse(BaseModel):
    account: str
    account_kind: str
    date_from: date
    date_to: date
    opening_balance: Money
    total_in: Money
    total_out: Money
    closing_balance: Money
    reconciles: bool = Field(description="opening + in - out == closing (checked on every statement).")
    lines: list[StatementLineResponse]

    @classmethod
    def of(cls, s: Statement) -> "StatementResponse":
        m = lambda kobo: Money.of(kobo, s.currency)  # noqa: E731
        return cls(
            account=s.account_label,
            account_kind=s.account_kind,
            date_from=s.date_from,
            date_to=s.date_to,
            opening_balance=m(s.opening_kobo),
            total_in=m(s.total_in_kobo),
            total_out=m(s.total_out_kobo),
            closing_balance=m(s.closing_kobo),
            reconciles=s.reconciles,
            lines=[
                StatementLineResponse(
                    transaction=TransactionSummary(**TransactionSummary.fields_of(line.txn)),
                    money_in=m(line.money_in_kobo),
                    money_out=m(line.money_out_kobo),
                    balance=m(line.balance_kobo),
                )
                for line in s.lines
            ],
        )


class BalancesResponse(BaseModel):
    salary_account: Money = Field(description="Everything in your salary account (from the ledger).")
    available_for_run_now: Money = Field(description="Salary not waiting for a payment's own automatic split.")
    wallets_total: Money
    in_transit: Money = Field(description="Set aside for beneficiary transfers that aren't confirmed yet.")
    total: Money = Field(description="salary_account + wallets_total + in_transit.")
    wallets: list[WalletSummary]


class PromptResponse(BaseModel):
    code: str
    message: str
    action: str


class PeriodResponse(BaseModel):
    label: str = Field(examples=["December 2026 (so far)"])
    month: str
    salary_received: Money = Field(description="Confirmed salary only. Wallet moves are never counted as income.")
    allocated_to_wallets: Money
    sent_to_beneficiaries: Money = Field(description="Transfers the bank CONFIRMED this month.")
    returned_from_failed_transfers: Money
    split_runs: int


class DashboardResponse(BaseModel):
    first_name: str
    verification_status: str
    salary_account: SalaryAccountResponse
    balances: BalancesResponse
    this_month: PeriodResponse
    salary_remaining_in_account: Money = Field(description="Salary not allocated (stays in the salary account).")
    next_expected_salary_date: date | None = Field(description="An ESTIMATE from your salary day, not a confirmation.")
    next_expected_split_date: date | None = Field(
        description="Splits run when salary is confirmed; this is the estimate."
    )
    expected_date_is_estimate: bool = True
    active_rules: int
    recent_splits: list[ExecutionSummary]
    recent_transactions: list[TransactionSummary]
    unread_notifications: int
    prompts: list[PromptResponse] = Field(description="Setup steps still to do, in order.")
    run_now_available: bool
    run_now_reason: str | None = Field(
        description="Why Run Now isn't offered: verification_required, no_active_rules or no_unallocated_funds."
    )


class DataExportRequest(BaseModel):
    password: str = Field(min_length=1, max_length=200, description="Your current password, to confirm it's you.")
