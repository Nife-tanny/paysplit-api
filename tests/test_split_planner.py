"""The pure split calculation (FR-19): no database, so every rule of the PRD is checked directly."""

import random
import uuid

from app.models.split import AllocationStatus, ExecutionStatus, SkipReason
from app.models.split_rule import AllocationType, DestinationType
from app.services.split_planner import RuleInput, TransferAllowance, overall_status, plan

NAIRA = 100
NO_LIMITS = TransferAllowance(single_max_kobo=10**15, remaining_today_kobo=10**15)


def rule(
    *,
    fixed: int | None = None,
    bps: int | None = None,
    to: DestinationType = DestinationType.WALLET,
    priority: int = 1,
    ready: bool = True,
    name: str = "x",
) -> RuleInput:
    return RuleInput(
        rule_id=uuid.uuid4(),
        priority=priority,
        destination_type=to,
        destination_id=uuid.uuid4(),
        destination_name=name,
        allocation_type=AllocationType.FIXED if fixed is not None else AllocationType.PERCENTAGE,
        fixed_amount_kobo=fixed,
        percentage_bps=bps,
        destination_ready=ready,
    )


def test_worked_example_skips_what_cannot_be_fully_funded_and_keeps_going() -> None:
    salary = 250_000 * NAIRA
    rules = [
        rule(fixed=100_000 * NAIRA, name="Rent"),
        rule(bps=2500, to=DestinationType.BENEFICIARY, name="Mum"),  # 62,500
        rule(fixed=120_000 * NAIRA, name="Car"),  # only 87,500 left -> skipped in full
        rule(bps=1000, name="Emergency"),  # 25,000 still fits
    ]
    result = plan(rules, base_kobo=salary, available_kobo=salary, transfers=NO_LIMITS)
    statuses = [(a.rule.destination_name, a.status, a.allocated_kobo) for a in result.allocations]
    assert statuses == [
        ("Rent", AllocationStatus.SUCCESSFUL, 100_000 * NAIRA),
        ("Mum", AllocationStatus.PENDING, 62_500 * NAIRA),
        ("Car", AllocationStatus.SKIPPED, 0),
        ("Emergency", AllocationStatus.SUCCESSFUL, 25_000 * NAIRA),
    ]
    car = result.allocations[2]
    assert car.skip_reason is SkipReason.INSUFFICIENT_FUNDS
    assert (car.requested_kobo, car.available_before_kobo) == (120_000 * NAIRA, 87_500 * NAIRA)
    assert result.remaining_kobo == 62_500 * NAIRA  # stays in the salary account
    assert result.status is ExecutionStatus.PENDING  # the beneficiary transfer isn't confirmed yet


def test_percentages_use_the_original_salary_not_what_is_left() -> None:
    result = plan([rule(fixed=50_000), rule(bps=5000)], base_kobo=100_000, available_kobo=100_000, transfers=NO_LIMITS)
    assert [a.requested_kobo for a in result.allocations] == [50_000, 50_000]  # 50% of 100,000, not of 50,000
    assert result.remaining_kobo == 0


def test_percentages_still_need_available_funds() -> None:
    result = plan([rule(fixed=60_000), rule(bps=5000)], base_kobo=100_000, available_kobo=100_000, transfers=NO_LIMITS)
    second = result.allocations[1]
    assert (second.status, second.skip_reason, second.available_before_kobo) == (
        AllocationStatus.SKIPPED,
        SkipReason.INSUFFICIENT_FUNDS,
        40_000,
    )
    assert result.status is ExecutionStatus.PARTIALLY_COMPLETED


def test_rounding_is_down_to_the_kobo() -> None:
    result = plan([rule(bps=3333)] * 3, base_kobo=100_001, available_kobo=100_001, transfers=NO_LIMITS)
    assert [a.requested_kobo for a in result.allocations] == [33_330, 33_330, 33_330]
    assert result.remaining_kobo == 11  # the leftover kobo stays with the user


def test_a_fixed_rule_is_never_partly_paid() -> None:
    result = plan([rule(fixed=100), rule(fixed=40)], base_kobo=99, available_kobo=99, transfers=NO_LIMITS)
    assert [(a.status, a.allocated_kobo) for a in result.allocations] == [
        (AllocationStatus.SKIPPED, 0),
        (AllocationStatus.SUCCESSFUL, 40),
    ]


def test_transfer_limits_skip_beneficiary_allocations_only() -> None:
    limits = TransferAllowance(single_max_kobo=1_000, remaining_today_kobo=1_500)
    rules = [
        rule(fixed=2_000, to=DestinationType.BENEFICIARY),  # over the single-transfer limit
        rule(fixed=1_000, to=DestinationType.BENEFICIARY),  # fits
        rule(fixed=1_000, to=DestinationType.BENEFICIARY),  # only 500 left for today
        rule(fixed=2_000),  # wallets have no transfer limit
    ]
    result = plan(rules, base_kobo=10_000, available_kobo=10_000, transfers=limits)
    assert [a.skip_reason for a in result.allocations] == [
        SkipReason.TRANSFER_LIMIT,
        None,
        SkipReason.TRANSFER_LIMIT,
        None,
    ]


def test_unavailable_destinations_and_zero_amounts_are_skipped() -> None:
    result = plan([rule(fixed=10, ready=False), rule(bps=1)], base_kobo=50, available_kobo=50, transfers=NO_LIMITS)
    assert [a.skip_reason for a in result.allocations] == [
        SkipReason.DESTINATION_UNAVAILABLE,
        SkipReason.AMOUNT_TOO_SMALL,  # 0.01% of 50 kobo rounds down to 0
    ]
    assert result.status is ExecutionStatus.FAILED


def test_overall_status_follows_fr19() -> None:
    s, p, f, k = (
        AllocationStatus.SUCCESSFUL,
        AllocationStatus.PENDING,
        AllocationStatus.FAILED,
        AllocationStatus.SKIPPED,
    )
    assert overall_status([s, s]) is ExecutionStatus.SUCCESSFUL
    assert overall_status([s, k]) is ExecutionStatus.PARTIALLY_COMPLETED
    assert overall_status([s, f]) is ExecutionStatus.PARTIALLY_COMPLETED
    assert overall_status([k, f]) is ExecutionStatus.FAILED
    assert overall_status([s, p, k]) is ExecutionStatus.PENDING
    assert overall_status([]) is ExecutionStatus.SUCCESSFUL  # no rules: nothing to do


def test_random_rule_sets_never_allocate_more_than_available() -> None:
    rng = random.Random(42)  # noqa: S311 - fixed seed: the same 500 test cases every run, not security
    for _ in range(500):
        rules = [
            rule(fixed=rng.randint(1, 50_000)) if rng.random() < 0.5 else rule(bps=rng.randint(1, 10_000))
            for _ in range(rng.randint(0, 10))
        ]
        base = rng.randint(0, 100_000)
        available = rng.randint(0, base)
        result = plan(rules, base_kobo=base, available_kobo=available, transfers=NO_LIMITS)
        assert 0 <= result.remaining_kobo <= available
        assert all(a.allocated_kobo in (0, a.requested_kobo) for a in result.allocations)  # never partial
