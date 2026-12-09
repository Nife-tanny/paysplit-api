"""All tables. Importing this package registers every model with Base.metadata (Alembic needs that)."""

from app.models.admin import Admin
from app.models.audit_log import AuditLog
from app.models.auth_session import AuthSession
from app.models.beneficiary import Beneficiary, BeneficiaryCategory, NameStatus, ResolvedAccountName
from app.models.kyc import KycStatus, KycVerification
from app.models.ledger import AccountType, LedgerAccount, LedgerEntry, LedgerTransaction, Side, TransactionKind
from app.models.notification import Notification, NotificationPreference
from app.models.one_time_token import OneTimeToken, TokenPurpose
from app.models.payout import AttemptAction, AttemptOutcome, Payout, PayoutAttempt, PayoutStatus
from app.models.salary import (
    IdentitySource,
    PaymentSource,
    PaymentStatus,
    SalaryAccount,
    SalaryAccountStatus,
    SalaryPayment,
)
from app.models.scheduler import RunStatus, RunTrigger, SchedulerRun
from app.models.split import (
    AllocationStatus,
    ExecutionStatus,
    ExecutionTrigger,
    SkipReason,
    SplitAllocation,
    SplitExecution,
)
from app.models.split_rule import AllocationType, DestinationType, RuleStatus, SplitRule
from app.models.user import User
from app.models.wallet import Wallet, WalletCategory
from app.models.webhook_event import WebhookEventRecord

__all__ = [
    "AccountType",
    "Admin",
    "AllocationType",
    "AuditLog",
    "AuthSession",
    "Beneficiary",
    "BeneficiaryCategory",
    "DestinationType",
    "NameStatus",
    "Notification",
    "NotificationPreference",
    "RunStatus",
    "RunTrigger",
    "SchedulerRun",
    "IdentitySource",
    "PaymentSource",
    "PaymentStatus",
    "AttemptAction",
    "AttemptOutcome",
    "Payout",
    "PayoutAttempt",
    "PayoutStatus",
    "ResolvedAccountName",
    "SalaryAccount",
    "SalaryAccountStatus",
    "SalaryPayment",
    "RuleStatus",
    "SplitRule",
    "AllocationStatus",
    "ExecutionStatus",
    "ExecutionTrigger",
    "SkipReason",
    "SplitAllocation",
    "SplitExecution",
    "KycStatus",
    "KycVerification",
    "LedgerAccount",
    "LedgerEntry",
    "LedgerTransaction",
    "OneTimeToken",
    "Side",
    "TokenPurpose",
    "TransactionKind",
    "User",
    "Wallet",
    "WalletCategory",
    "WebhookEventRecord",
]
