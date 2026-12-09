"""Response shapes for the ledger integrity check."""

import uuid
from datetime import datetime

from pydantic import BaseModel, Field

from app.schemas.common import Money


class LedgerIntegrityResponse(BaseModel):
    ok: bool = Field(description="True when every check below passes.")
    checked_at: datetime
    transactions_checked: int
    total_debits: Money
    total_credits: Money = Field(description="Must equal total_debits (double-entry).")
    unbalanced_transaction_ids: list[uuid.UUID] = Field(description="Must be empty. At most 50 are listed.")
    negative_account_ids: list[uuid.UUID] = Field(description="User accounts below zero. Must be empty.")
    provider_cash: Money = Field(description="What PaySplit should hold at the payment provider, per the ledger.")
    provider_fees: Money = Field(description="Provider fees PaySplit absorbed on pay-ins (users get the full amount).")
    owed_to_users: Money = Field(
        description="Salary + wallet balances + payouts in transit. Must equal provider_cash + provider_fees."
    )
