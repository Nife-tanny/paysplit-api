"""The split calculation (FR-18, FR-19) as a PURE function: numbers in, decisions out.

No database, no provider, no clock. The engine (services/splits.py) gathers the inputs,
calls plan(), and then records exactly what plan() decided. Run Now's preview calls the
same function, so what the user reviews is what will run (if nothing changes meanwhile).

The rules, straight from FR-19:
- rules are evaluated in the order given (priority 1..10, earlier-created first on ties);
- a percentage asks for base x percentage, ROUNDED DOWN to the kobo (base = the original
  confirmed salary for an automatic run);
- every rule, fixed or percentage, must fit in what is left after earlier allocations;
  if it doesn't, it is SKIPPED in full ("Skipped - Insufficient Funds"), never partly paid,
  and its requested and available amounts are recorded;
- later rules are still evaluated against what is left;
- whatever is left stays in the salary account.
"""

import uuid
from dataclasses import dataclass

from app.models.split import AllocationStatus, ExecutionStatus, SkipReason
from app.models.split_rule import FULL_PERCENT_BPS, AllocationType, DestinationType


@dataclass(frozen=True)
class RuleInput:
    rule_id: uuid.UUID
    priority: int
    destination_type: DestinationType
    destination_id: uuid.UUID
    destination_name: str
    allocation_type: AllocationType
    fixed_amount_kobo: int | None
    percentage_bps: int | None
    # False when the wallet/beneficiary was deleted or the beneficiary's name isn't verified.
    destination_ready: bool


@dataclass(frozen=True)
class TransferAllowance:
    """Beneficiary transfer limits for this user (services/limits.py), already reduced by today's transfers."""

    single_max_kobo: int
    remaining_today_kobo: int


@dataclass(frozen=True)
class PlannedAllocation:
    rule: RuleInput
    position: int
    requested_kobo: int
    available_before_kobo: int
    status: AllocationStatus  # SUCCESSFUL (wallet), PENDING (beneficiary payout) or SKIPPED
    skip_reason: SkipReason | None

    @property
    def allocated_kobo(self) -> int:
        return 0 if self.status is AllocationStatus.SKIPPED else self.requested_kobo


@dataclass(frozen=True)
class Plan:
    base_kobo: int
    available_kobo: int
    allocations: list[PlannedAllocation]

    @property
    def to_wallets_kobo(self) -> int:
        return sum(a.allocated_kobo for a in self.allocations if a.rule.destination_type is DestinationType.WALLET)

    @property
    def to_beneficiaries_kobo(self) -> int:
        return sum(a.allocated_kobo for a in self.allocations if a.rule.destination_type is DestinationType.BENEFICIARY)

    @property
    def remaining_kobo(self) -> int:
        return self.available_kobo - self.to_wallets_kobo - self.to_beneficiaries_kobo

    @property
    def status(self) -> ExecutionStatus:
        return overall_status([a.status for a in self.allocations])


def requested_amount(rule: RuleInput, base_kobo: int) -> int:
    if rule.allocation_type is AllocationType.FIXED:
        return rule.fixed_amount_kobo or 0
    # Integer maths: // rounds DOWN, so allocations can never add up to more than the base.
    return base_kobo * (rule.percentage_bps or 0) // FULL_PERCENT_BPS


def plan(rules: list[RuleInput], *, base_kobo: int, available_kobo: int, transfers: TransferAllowance) -> Plan:
    if base_kobo < 0 or available_kobo < 0:
        raise ValueError("amounts can't be negative")
    remaining = available_kobo
    transfer_room = transfers.remaining_today_kobo
    planned: list[PlannedAllocation] = []
    for position, rule in enumerate(rules, start=1):
        requested = requested_amount(rule, base_kobo)
        is_transfer = rule.destination_type is DestinationType.BENEFICIARY
        reason: SkipReason | None = None
        if not rule.destination_ready:
            reason = SkipReason.DESTINATION_UNAVAILABLE
        elif requested <= 0:
            reason = SkipReason.AMOUNT_TOO_SMALL
        elif requested > remaining:
            reason = SkipReason.INSUFFICIENT_FUNDS
        elif is_transfer and (requested > transfers.single_max_kobo or requested > transfer_room):
            reason = SkipReason.TRANSFER_LIMIT

        if reason is not None:
            status = AllocationStatus.SKIPPED
        else:
            # A wallet is credited at once. A beneficiary's money is set aside now and
            # becomes successful only when the provider confirms the transfer (stage 7).
            status = AllocationStatus.PENDING if is_transfer else AllocationStatus.SUCCESSFUL
        planned.append(
            PlannedAllocation(
                rule=rule,
                position=position,
                requested_kobo=max(requested, 0),
                available_before_kobo=remaining,
                status=status,
                skip_reason=reason,
            )
        )
        if reason is None:
            remaining -= requested
            if is_transfer:
                transfer_room -= requested
    return Plan(base_kobo=base_kobo, available_kobo=available_kobo, allocations=planned)


def overall_status(statuses: list[AllocationStatus]) -> ExecutionStatus:
    """FR-19: Pending while anything awaits confirmation; Successful when everything applicable
    succeeded; Partially Completed when some succeeded and others were skipped or failed;
    Failed when nothing succeeded. A run with no rules at all moved nothing and lost nothing,
    so it counts as Successful (the engine adds a note saying so)."""
    if AllocationStatus.PENDING in statuses:
        return ExecutionStatus.PENDING
    succeeded = statuses.count(AllocationStatus.SUCCESSFUL)
    if succeeded == len(statuses):
        return ExecutionStatus.SUCCESSFUL
    if succeeded > 0:
        return ExecutionStatus.PARTIALLY_COMPLETED
    return ExecutionStatus.FAILED
