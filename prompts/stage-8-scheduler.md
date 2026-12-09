# Stage 8 thread prompt: scheduler (missed runs, reconciliation, reminders, monthly summary)

## Goal
Run PaySplit's background work reliably on Render's free plan: catch confirmed salary payments
that missed their split, reconcile pending pay-ins and uncertain payouts with Flutterwave, check
the ledger daily, remind users before an expected salary date, and send a monthly split summary.
Never run the same job twice for the same period, and catch up after missed runs.

## Context
- Render free: no cron jobs, sleeps after 15 idle minutes. A GitHub Actions workflow already pings
  `/health` every 10 minutes (`.github/workflows/keepalive.yml`, repo variable PAYSPLIT_BASE_URL).
- Stage 6: `splits.payments_awaiting_split()` and `splits.run_automatic()` (UNIQUE salary_payment_id).
- Stage 5: admin pay-ins can stay `pending` if the webhook never comes (`payins.apply_payin`,
  `mark_admin_payin_unknown`, provider `find_payin`).
- Stage 7: `payouts.process_due(db, router.payments_for)` sends due retries and checks uncertain
  transfers; retries that fall due later only ran on admin calls until now.
- Stage 2: `ledger.check_integrity()`. Stage 4: expected salary day (display only, FR-08).
- Neon is unreachable from cloud threads: use local Postgres for tests.

## In scope
- `scheduler_runs` table (UNIQUE job + period, lease), `notifications` table (UNIQUE user + dedupe key).
- Jobs: missed_splits, payin_reconciliation, payout_reconciliation (every tick); ledger_integrity,
  upcoming_split_reminders (daily, after 8 AM Lagos); monthly_summary (monthly).
- `POST /v1/internal/scheduler/tick` (X-Scheduler-Token), admin run/jobs/runs endpoints,
  `GET /v1/notifications` (+ mark read), `GET /v1/me/monthly-summary`.
- Workflow: the keep-alive workflow also calls the tick (repo secret SCHEDULER_TOKEN).
- Docs: docs/scheduler.md, decisions.md, deploy guide, .env.example, render.yaml, OpenAPI text, recap.

## Out of scope
- Email delivery and notification preferences (stage 11). History, statements, dashboard (stage 9).
- The payout adapter and scripts/sandbox_check.py (a parallel thread owns them).

## Acceptance criteria
- Scope "Scheduling": reliable pay-cycle scheduler + manual trigger; missed-run handling; no duplicate
  runs for the same cycle. FR-18/FR-28: a confirmed payment is split exactly once, even if the
  webhook-time split crashed. FR-28: uncertain transfers are checked before retries, on a timer.
- Scope "Reconciliation": mismatches are detected and surfaced (daily ledger check, errors logged).
- Scope notifications: upcoming scheduled split; monthly split summary (FR-24: no duplicates, no
  sensitive data). Timezone-aware (Africa/Lagos).
- Security: the tick endpoint is closed without a configured token; wrong token = 401; admin-only
  admin endpoints; audit log for admin runs.

## Definition of done
- Tests: token checks, missed split recovered once, daily jobs wait for 8 AM, once per period,
  concurrent ticks run each job once, crashed lease taken over, failing job retried and capped,
  payout retry sent by the scheduler, pay-in reconciliation (credited / not found / provider down),
  reminders (once per date, not without rules, not after early salary, day 31 in February), monthly
  summary reconciles and is sent once, notifications ownership, admin endpoints protected.
- Full suite + ruff + alembic check green; app started and endpoints called; recap written.
