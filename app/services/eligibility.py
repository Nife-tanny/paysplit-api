"""Financial eligibility: what a user may do before and after KYC approval (FR-06).

The PRD splits actions into two groups:
- ALLOWED after email verification, before KYC: viewing the dashboard, profile and
  status, continuing onboarding, and CONFIGURATION (wallets, beneficiaries, draft
  split rules). Those endpoints simply don't call this module.
- RESTRICTED until KYC is approved: anything that executes or moves money (the
  list in RestrictedAction). Every such endpoint calls `ensure_allowed` (or uses
  the `require_eligible` dependency in app/api/deps.py) on the SERVER, so a
  direct API call can't skip the check the way it could skip a hidden button.

Passing this check is necessary, not sufficient: limits (app/services/limits.py),
available funds (ledger) and provider authorisation are still checked afterwards
(FR-06: "KYC approval alone does not bypass ... controls").
"""

from dataclasses import dataclass
from enum import StrEnum

from app.core.errors import AppError
from app.models.kyc import KycStatus
from app.models.user import User
from app.services.kyc import NEXT_STEPS, STATUS_LABELS


class RestrictedAction(StrEnum):
    """FR-06 "Restricted actions before KYC approval". Used by stages 4-7 and FR-11."""

    ACTIVATE_SPLIT_RULE = "activate_split_rule"
    RUN_SPLIT = "run_split"
    RECEIVE_SALARY = "receive_salary"  # includes getting a salary collection account
    TRANSFER_TO_BENEFICIARY = "transfer_to_beneficiary"
    MOVE_WALLET_TO_SALARY = "move_wallet_to_salary"


ACTION_LABELS: dict[RestrictedAction, str] = {
    RestrictedAction.ACTIVATE_SPLIT_RULE: "Activate split rules",
    RestrictedAction.RUN_SPLIT: "Run splits (automatic or Run Now)",
    RestrictedAction.RECEIVE_SALARY: "Get a salary account and receive salary",
    RestrictedAction.TRANSFER_TO_BENEFICIARY: "Send money to beneficiaries",
    RestrictedAction.MOVE_WALLET_TO_SALARY: "Move money from a wallet to the salary account",
}

# Shown to the user so they know what they CAN do while waiting (FR-02).
ALLOWED_BEFORE_KYC = [
    "View your dashboard, profile and verification status",
    "Continue onboarding",
    "Create and edit wallets",
    "Add and edit beneficiaries",
    "Create and edit draft split rules",
]


@dataclass(frozen=True)
class Blocker:
    code: str
    message: str
    next_step: str | None


def blocker_for(user: User) -> Blocker | None:
    """Why this user can't do restricted actions yet, or None if they can. Checked in onboarding order."""
    if not user.is_email_verified:
        return Blocker("email_not_verified", "Verify your email first.", "Open the link in your verification email.")
    if not user.has_profile:
        return Blocker(
            "profile_incomplete", "Complete your profile first.", "Add your country and phone: PUT /v1/me/profile."
        )
    if not user.is_kyc_approved:
        status = KycStatus(user.kyc_status)
        return Blocker(
            "kyc_required",
            f"Identity verification is required for this action (your status: {STATUS_LABELS[status]}).",
            NEXT_STEPS[status],
        )
    return None


def ensure_allowed(user: User, action: RestrictedAction) -> None:
    """Raise 403 with the reason and the next step if the user can't do `action` yet."""
    blocker = blocker_for(user)
    if blocker is not None:
        raise AppError(
            blocker.code,
            blocker.message,
            status_code=403,
            details={"action": action.value, "kyc_status": user.kyc_status, "next_step": blocker.next_step},
        )
