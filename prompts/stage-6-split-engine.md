# Stage 6 thread prompt: split engine + Run Now (+ FR-11 Move to Salary Account)

## Goal
Turn a confirmed salary into allocations, following the user's active rules exactly as FR-19
describes, exactly once per salary payment, and let the user run the same logic on demand
(Run Now) after reviewing a preview. Also let users move wallet money back to the salary account.

## Context
- Stage 4 (rules: `split_rules.active_rules_in_order`) is PR 6; stage 5 (confirmed pay-ins,
  `salary_payments.split_eligible`) is PR 7. This branch is based on stage 5's branch.
- Ledger recipes: `allocate_to_wallet`, `move_wallet_to_salary`; account `payouts_in_transit`
  for money set aside for transfers. Limits: `limits.limits_for` (₦1m per transfer, ₦5m per day).
- Eligibility: `RestrictedAction.RUN_SPLIT`, `RestrictedAction.MOVE_WALLET_TO_SALARY`.
- Nife (Dec 9): run stages 4, 5, 6 back to back; core money flow is the priority; include FR-11
  as an internal ledger move unless declined.
- Source of truth: PRD v1.2 FR-18, FR-19, FR-20, FR-11, FR-32 (inspect the resulting split).

## In scope
- Automatic split after each confirmed, split-eligible salary payment (one per payment).
- Run Now: preview (nothing moves) and confirm (preview token + confirm + Idempotency-Key).
- Split history list and detail (rule/destination snapshot), admin list/detail.
- Beneficiary allocations set aside in the ledger as `pending` (the transfer itself is stage 7).
- FR-11: Move to Salary Account with preview, Idempotency-Key, KYC check.

## Out of scope
- Sending beneficiary transfers, retries and reconciliation (stage 7). Missed-run sweeps on a
  schedule (stage 8). Notifications (stage 11). Receipts and statements (stage 9).

## Acceptance criteria
- FR-18: only active rules, priority order, no duplicate execution for a salary payment, funds,
  eligibility and limits checked, each rule execution recorded with its transaction, pending
  allocations not counted as successful; Run Now previews first, uses only unallocated funds,
  recorded separately, never splits a salary payment again.
- FR-19: skip-in-full for unfundable rules with requested and available amounts, percentages of
  the original salary, available-funds check for percentages too, four statuses, rounding down,
  remainder stays in the salary account.
- FR-20: history with totals and status; detail with rule, destination, requested and actual
  amounts, priority, status, skip reason; history survives edits and deletions.
- FR-11: amount over balance rejected, internal movement (not a beneficiary transfer), duplicate
  requests can't move money twice, fee shown (₦0.00).

## Definition of done
- Pure planner unit tests (including 500 random rule sets) and API tests: duplicate and concurrent
  webhooks, interrupted split finished by a retry, held pay-ins, stale preview, concurrent Run Now
  clicks, concurrent wallet moves, KYC required, user A vs user B, admin access.
- Full suite + ruff green; live run through the app with a real Didit sandbox approval and a
  real Flutterwave test pay-in; decisions logged; OpenAPI descriptions; recap.
