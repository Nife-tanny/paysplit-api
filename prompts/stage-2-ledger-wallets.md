# Stage 2 thread prompt: double-entry ledger + wallets

## Goal
Give PaySplit a trustworthy record of money (a double-entry ledger in kobo) and let users create
and manage wallets, so the split engine (stage 6) and payouts (stage 7) only have to call
well-tested ledger functions.

## Context
- Stage 0 (PR #1) skeleton, providers, CI. Stage 1 (PR #2, branch `claude/project-thread-wip7b2`):
  PostgreSQL + Alembic, auth, audit log (append-only trigger `forbid_update_delete()`), admin auth.
  This stage's branch is based on stage 1's and its PR targets it.
- Source of truth: PRD v1.2 FR-09, FR-10, FR-11 (should have), FR-26, FR-27, FR-28 (ledger part),
  FR-06 (wallets allowed before KYC); Scope "Money representation", "Double-entry ledger",
  "Idempotency"; Backend brief "amounts always reconcile, nothing lost or created".
- Paystack virtual accounts and transfers are blocked pending Nife's provider decision: the ledger
  must not depend on any provider. Neon is unreachable from the cloud box: test on local Postgres.

## In scope
- Tables `ledger_accounts`, `ledger_transactions`, `ledger_entries`, `wallets` (migration 0002).
- Ledger service: accounts, `post_transaction` (validation, locks, idempotent reference, balance
  checks), `reverse_transaction`, balances, per-kind totals, recipes (salary receipt, wallet
  allocation, wallet→salary), integrity check.
- Database guards: append-only, balanced at commit, positive BIGINT amounts, currency FK, unique
  reference, reverse-once.
- Wallet endpoints: categories, create, list (paginated, filters), detail, patch, delete (archive),
  activity. Admin `GET /v1/admin/ledger/integrity`.

## Out of scope
- Salary account provisioning and pay-in webhook (stage 5), split engine and Idempotency-Key header
  (stage 6), transfers (stage 7), FR-11 endpoint (optional, later), split-rule link on wallets (stage 4),
  balances dashboard and statements (stage 9).

## Acceptance criteria
- FR-09: name + category required, optional positive target in kobo, optional description, PRD
  categories, starts at zero, appears in list, editable, can't be deleted while holding money,
  linked to the correct user.
- FR-10: detail shows name, category, target + progress, available balance, total allocated, total
  moved to salary, pending amount, activity; target is informational; balances agree with the ledger.
- FR-26: only the owner can see or change a wallet (others get 404); all endpoints require sign-in;
  admin tokens refused; sensitive actions audited.
- FR-27: double-entry, unique reference per transaction, kinds distinguishable, entries balance,
  reversals are new entries, balances derived from the ledger.
- FR-28 (ledger part): the same reference can't post twice, even concurrently.

## Definition of done
- All tests pass locally and in CI, including: overspend refused, concurrent allocations never
  overspend, duplicate references under concurrency, reverse-once under concurrency, delete vs
  allocation race, raw-SQL attempts to break the ledger, cross-user access, unauthorized access.
- App started and every new endpoint called (requests + responses in the recap).
- Each acceptance criterion marked met / not met. Deployed check marked pending (Render not set up).
- docs/decisions.md, docs/ledger.md and OpenAPI descriptions updated; recap written.
