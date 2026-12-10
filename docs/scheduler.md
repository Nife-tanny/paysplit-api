# Scheduler (stage 8)

## In one paragraph
A night watchman does rounds every 10 minutes. Something external knocks on the door (the GitHub
Actions workflow calls `POST /v1/internal/scheduler/tick` with a secret header), and the watchman
walks the same list each time, asking "is anything due **as of now**?". Because no job depends on
running at an exact minute, a late or missed knock loses nothing: the next round catches up.

## The jobs
| Job | When | What it does | PRD / Scope |
|---|---|---|---|
| `missed_splits` | every tick | Confirmed salary with no split yet (the webhook-time split crashed): split it now. Skips payments confirmed under 2 minutes ago (their own split is probably running). | FR-18, FR-28, Scope "missed-run handling" |
| `payin_reconciliation` | every tick | Admin pay-ins still `pending` after 1 minute: ask Flutterwave. Credited exactly once, or failed after 30 minutes if Flutterwave never saw it. | FR-32, Scope "reconciliation" |
| `payout_reconciliation` | every tick | Runs the stage 7 payout worker: sends due retries, checks uncertain transfers before any retry. | FR-28 |
| `ledger_integrity` | daily, after 8 AM Lagos | Re-adds the whole ledger (debits = credits, no negative balances, liabilities = cash + fees). Also counts payouts needing review, pay-ins pending over 1 hour, payments held. A mismatch is logged as an error (reaches Sentry). | FR-27, Scope "mismatches are detected and surfaced" |
| `upcoming_split_reminders` | daily, after 8 AM Lagos | Verified users with a salary account, active rules and an expected salary date 0–2 days away get one in-app reminder per expected date, listing their rules. Skipped if the salary already arrived this cycle. | Scope "upcoming scheduled split" notification, FR-08 (date is display-only) |
| `monthly_summary` | monthly, first tick after 8 AM Lagos on/after the 1st | Last month's summary for every user with ledger movements: salary received, allocated, sent, returned, skipped, balances. Built from the ledger, so it always reconciles. | FR-24, Scope "monthly split summary" |

## How "no duplicate runs" is guaranteed (three layers)
1. **`scheduler_runs` UNIQUE (job, period_key)**. Daily jobs: the Lagos date (`2026-12-09`).
   Monthly: the month summarised (`2026-11`). Tick jobs: a 5-minute UTC window (`tick:2026-12-09T18:40`).
2. **Lease**. A `running` row has `lease_expires_at` (10 minutes). A second tick at the same moment
   sees a live lease and skips (`skipped_running`). If the runner crashed, the lease runs out and the
   next tick takes over (`attempts` + 1). Failed runs retry on the next tick, up to 5 times for daily
   and monthly jobs; then `skipped_gave_up` until an admin runs it.
3. **The work itself is idempotent**: one split per salary payment (UNIQUE `salary_payment_id`),
   payouts follow the stage 7 state machine and leases, notifications are UNIQUE per (user, event).
   Layers 1 and 2 save work; layer 3 is what protects the money.

Tested: four ticks at the same moment run each job once; a crashed run is taken over; a failing job
doesn't stop the others and stops retrying after 5 attempts.

## Why an external trigger (and not an in-process timer)
- Render free has **no cron jobs** and **sleeps** after 15 idle minutes: a timer inside the app stops
  when the app sleeps, so it can't wake itself up. An outside call wakes it.
- The keep-alive workflow already ran every 10 minutes; the tick is one more step in it.
- With an in-process timer, two app instances (or a restart mid-deploy) would both run jobs; with
  the lease that would be safe, but the external trigger keeps one clear source of truth.
- *Not chosen*: APScheduler/Celery beat (needs an always-on process, dies on sleep), Render cron jobs
  (paid), cron-job.org (another account and another secret holder; a fine fallback if GitHub's schedule
  is unreliable: it just needs to POST with the header).
- Limitation: GitHub may start scheduled workflows several minutes late, and disables schedules in a
  repo with no activity for 60 days. Both are fine for an assessment; every job catches up.

## If GitHub's schedule never fires (seen Dec 9)

On Dec 9 the workflow had **0 scheduled runs** in 12 hours (only one manual run), so the scheduler
did not tick and Render could sleep. Check it at GitHub > Actions > "Keep alive and scheduler tick":
runs should show the event `schedule` every 10–20 minutes.

Likely cause: GitHub runs a schedule as the person who last changed the `cron:` line, and every
commit to this file was authored by the coding agent's email, which belongs to no GitHub account.
Fix, in order:
1. On GitHub, open `.github/workflows/keepalive.yml` > pencil icon, change the cron line to
   `- cron: "3-59/10 * * * *"` (minutes 3, 13, 23...: GitHub recommends avoiding the top of the hour),
   and commit to `main` from your own account. Check the Actions tab ~30 minutes later.
2. If there are still no `schedule` runs, use cron-job.org (free): a job every 10 minutes,
   `POST https://<your-service>.onrender.com/v1/internal/scheduler/tick`, header
   `X-Scheduler-Token: <same value as SCHEDULER_TOKEN on Render>`, and a second job `GET /health`.
   The token is entered only in cron-job.org's form, never in chat or the repo. Every job is
   idempotent, so GitHub and cron-job.org both ticking is harmless.
3. Check it's ticking: `python scripts/scheduler_status.py --base-url <live URL>` signs in as an admin
   (`SMOKE_ADMIN_EMAIL` / `SMOKE_ADMIN_PASSWORD` from `.env`) and lists each job's latest run plus the
   cron-triggered ticks of the last 2 hours with the gap between them (about 10 minutes). It exits 1
   if the newest cron tick is older than 25 minutes. cron-job.org's job history page shows the same
   from the caller's side (HTTP 200 and the jobs each tick ran).

## Security
- The tick endpoint takes no user login: it is called by a machine. It requires the
  `X-Scheduler-Token` header to equal `SCHEDULER_TOKEN` (constant-time comparison). If the server has
  no token, it answers `503` and does nothing: it is never open. Rate limited (10/minute).
- The token lives in Render's environment and in a GitHub **secret** (masked in logs), never in the repo.
- Run rows store counts only; an error stores the exception class name, never its message.
- Admins can run jobs (`POST /v1/admin/scheduler/run`, audited as `admin.scheduler_run`) and see
  history (`GET /v1/admin/scheduler/runs`, `GET /v1/admin/scheduler/jobs`).

## Time zone
Everything a person sees is Lagos time (`Africa/Lagos`, UTC+1, no daylight saving): "after 8 AM",
"the 1st of the month", the expected salary date. Stored timestamps are UTC.

## Endpoints
- `POST /v1/internal/scheduler/tick` (header `X-Scheduler-Token`)
- `POST /v1/admin/scheduler/run` (optional body `{"jobs": ["monthly_summary"]}`)
- `GET /v1/admin/scheduler/jobs`, `GET /v1/admin/scheduler/runs?job=&status=`
- `GET /v1/notifications`, `POST /v1/notifications/{id}/read`, `POST /v1/notifications/read-all`
- `GET /v1/me/monthly-summary?month=YYYY-MM`

## Known gaps
- A virtual-account pay-in whose webhook is lost entirely is not discovered by the scheduler (there is
  no PaySplit record to reconcile). Flutterwave retries failed webhooks; listing provider transactions
  per account would close this, at the cost of many API calls.
- Notifications are in-app only in this stage. Stage 11 adds email and preferences.
