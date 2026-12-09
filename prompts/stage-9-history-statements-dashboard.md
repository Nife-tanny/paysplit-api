# Stage 9 thread prompt: history, balances, dashboard, receipts, CSV/PDF statements, data export

## Goal
Let a user see every movement of their money, open any transaction, download receipts and
statements (CSV and PDF) that reconcile, see a dashboard that agrees with the ledger, and
download all their data.

## Context
- Ledger (stage 2): every movement is a ledger transaction with a unique reference and `details`
  (wallet_id, beneficiary_id, split ids, payout_id). Reversals point at what they reverse.
- Splits (stage 6) and payouts (stage 7) hold rule snapshots and transfer status; salary payments
  (stage 5) hold provider transaction ids. Stage 8 added `ledger.balances_at`, `period_movements`
  and the monthly summary.
- Built on the stage 8 branch (PR 10).

## In scope
- `GET /v1/transactions` (+ filters, search), `GET /v1/transactions/{id}`, receipts (JSON + PDF),
  `GET /v1/statements` (JSON / CSV / PDF), `GET /v1/dashboard`, `GET /v1/balances`, `POST /v1/me/export`.
- Docs: docs/history.md, decisions.md, OpenAPI text, recap.

## Out of scope
- Admin views (stage 10), email receipts per disbursement (stage 11).

## Acceptance criteria
- FR-21: salary account details, current balance, salary received in a labelled period, total
  allocated, wallet total, salary remaining, next expected salary/split date (labelled expected),
  recent splits, wallets, recent transactions, setup prompts; internal allocations not counted as
  income; pending not shown as success; Run Now offered only with unallocated funds.
- FR-22: all movement types incl. reversals and pending/retrying/failed; each with reference,
  description, type, source, destination, date, amount, status; filters by type, status, wallet,
  beneficiary, date range; search; failed/reversed visible; no duplicates from duplicate events.
- FR-23: detail with links to rule/execution, provider reference, fees; failed shows reason/next
  step; uncertain not shown as failed; receipts for successful only; statements CSV/PDF reconcile.
- FR-26: user A can't see user B's transactions, receipts, statements; account numbers masked.
- Scope: user data export; no sensitive data.

## Definition of done
- Tests for each criterion above incl. failure cases (failed transfer, pending receipt 409, other
  user 404, duplicate webhook, invalid periods, CSV injection, wrong export password, rate limit).
- Full suite + ruff green; app run locally and endpoints called; recap written.
