# Stage 7 thread prompt: payouts, retries, transfer callbacks, reconciliation

## Goal
Send the beneficiary transfers that the split engine (stage 6) leaves `pending`, through
Flutterwave, so that a beneficiary is paid exactly once per instruction, failures leave balances
correct, every attempt is recorded, and uncertain results are re-checked with Flutterwave before
anything is retried.

## Context
- Stage 6 (PR 8) reserves each beneficiary allocation in the ledger (`user_salary` ->
  `payouts_in_transit`) with a unique `payout_reference` (`psout_<hex>`) and status `pending`.
  `split_planner.overall_status` gives the execution status from allocation statuses.
- Ledger: `reverse_transaction` (mirror entries, never edits), `TransactionKind.TRANSFER_SETTLEMENT`.
- Webhook route `/webhooks/flutterwave` already verifies `verif-hash` (FLUTTERWAVE_SECRET_HASH) and
  maps `transfer.completed` to `TRANSFER_UPDATED`; nothing acts on it yet.
- Flutterwave test transfers need IP whitelisting (stage 0 finding). Render free has no fixed
  outbound IP. **Nife's decision (Dec 9)**: route ONLY Flutterwave transfer-create and
  transfer-status calls through Fixie's free proxy (`FIXIE_URL`, contains credentials: never
  log it). If `FIXIE_URL` is missing, transfers fail with a clear error and never go direct.
  Everything else goes direct. Fixie free plan: 500 requests/month.
- Wallet allocations are internal ledger moves and already settle instantly in stage 6.
- Source of truth: PRD v1.2 FR-18 (provider timeouts reconciled before retries), FR-20 (pending and
  failed transfers show their latest status), FR-23 (uncertain is not shown as failed; provider
  reference and fees), FR-27 (reversals as new entries), FR-28 (unique transfer reference, no second
  payment on retry, reconcile before retry, record retry attempts, no wrong balances after failure,
  traceable to salary payment and rule). Scope: statuses pending / success / failed / retrying;
  reconciliation detects and surfaces mismatches.

## In scope
- `payouts` + `payout_attempts` tables (migration 0007). One payout per beneficiary allocation,
  created in the same database transaction as the split.
- Flutterwave adapter: `transfer`, `verify_transfer` (by reference), through Fixie only.
- Payout worker: send due payouts, re-check uncertain ones, retry definite failures with backoff
  (max 3 sends), settle on success, reverse on final failure, update allocation + execution status.
- `transfer.completed` webhook: dedupe, re-check with Flutterwave, apply.
- User endpoints: list / detail of their payouts with attempts. Admin: list / detail, run the
  worker now, reconcile one payout now, transfer setup check.
- Docs: decisions.md, deploy guide (FIXIE_URL + whitelisting), .env.example, OpenAPI text, recap.

## Out of scope
- The scheduler that runs the worker on a timer (stage 8; until then the worker runs after each
  split and on the admin endpoint). Notifications and receipts (stages 9 and 11).

## Acceptance criteria
- FR-28: unique reference per transfer; a retry never creates a second payment for the same
  instruction (same reference until Flutterwave says it failed); pending/uncertain results are
  re-checked first; failed transfers are reversed; each attempt and its outcome is recorded;
  every payout links to its allocation, execution, salary payment and rule.
- FR-18/FR-20/FR-23: pending/retrying shown as pending, never as failed; the split's status moves
  from Pending to Successful / Partially Completed / Failed when its transfers finish.
- Webhooks: duplicates change nothing, out-of-order or late events never move a final status back.
- `FIXIE_URL` missing: a clear `proxy_not_configured` error, no direct call.

## Definition of done
- Tests: success, failure + reversal, retries with recorded attempts, timeouts reconciled before a
  retry, duplicate + out-of-order webhooks, concurrent workers send once, user A can't see user B's
  payouts, missing proxy, proxy used only for transfer calls, mock reference suffixes.
- Full suite + ruff green; app started and endpoints called; decisions logged; recap with exact
  steps for Nife to verify live transfers on Render (the cloud thread's IP can't be whitelisted).
