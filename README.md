# PaySplit API

PaySplit routes a user's **confirmed** salary into savings **wallets** and external
**beneficiaries**, following split rules the user sets. This repository is the backend:
a documented REST API plus the engine behind it (verification, split engine, double-entry
ledger, scheduler, payments). There is no UI.

Built for the Talent Nation backend assessment. Source of truth: PRD v1.2, the Project
Scope and the Backend role brief.

**Live API:** https://paysplit-api-m3xg.onrender.com
([interactive docs](https://paysplit-api-m3xg.onrender.com/docs) ·
[OpenAPI JSON](https://paysplit-api-m3xg.onrender.com/openapi.json) · [health](https://paysplit-api-m3xg.onrender.com/health)).
Render's free plan sleeps after 15 idle minutes, so the first call can take about a minute.

| You want to... | Go to |
|---|---|
| Try the API | [`docs/api-examples.md`](docs/api-examples.md) (curl, the main flow) or the Postman collection [`docs/postman/PaySplit.postman_collection.json`](docs/postman/PaySplit.postman_collection.json) |
| Read the spec | [`docs/openapi.json`](docs/openapi.json) (same as `/openapi.json`; regenerate with `python scripts/export_api_docs.py`) |
| See it work end to end | `python scripts/smoke_test.py` ([below](#smoke-test-against-the-live-api)) |
| Understand the design | [Approach](#approach) below, then [`docs/decisions.md`](docs/decisions.md) (every decision, why, alternatives) |
| Watch the demo | [`docs/demo-script.md`](docs/demo-script.md) (what the 3–5 minute demo shows) |

All stages of the plan are built: auth and sessions, double-entry ledger and wallets, profile + KYC
(Didit), beneficiaries and split rules, Flutterwave salary account and verified pay-ins, split engine
with Run Now, payouts with retries and reconciliation, scheduler, history/statements/dashboard, admin
views, notifications, and this documentation stage. See [Known limitations](#known-limitations) for
what the sandboxes don't allow.

## Tech stack

| Concern | Choice |
|---------|--------|
| Language / framework | Python 3.13, FastAPI (OpenAPI generated from code) |
| Database | PostgreSQL on Neon, SQLAlchemy 2 + psycopg 3, Alembic migrations |
| Auth | Argon2id passwords, JWT access tokens (15 min) + rotating refresh tokens, server-side sessions |
| KYC | Didit sandbox (BVN/NIN lookup + liveness on Didit's hosted page) |
| Payments | Flutterwave test mode for salary (virtual) accounts, pay-ins and payouts; account-name lookup Flutterwave first, Paystack fallback |
| Email | Brevo HTTPS API |
| Hosting | Render free web service (`render.yaml`) |
| CI | GitHub Actions: ruff + pytest on every push |
| Observability | JSON logs with PII redaction, request IDs, `/health`, optional Sentry |

Why each tool was chosen: [`docs/decisions.md`](docs/decisions.md).

## Run it locally

Needs Python 3.13.

```bash
git clone https://github.com/Nife-tanny/paysplit-api.git
cd paysplit-api
python -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
cp .env.example .env                 # then put YOUR sandbox values in .env (never commit it)
alembic upgrade head                 # create/update the database tables (uses DATABASE_URL)
uvicorn app.main:app --reload --port 8000
```

Create an admin (there is no admin sign-up endpoint, on purpose):

```bash
python scripts/create_admin.py --email you@example.com --first-name Ada --last-name Obi
```

- Health check: http://localhost:8000/health
- Interactive API docs (Swagger UI): http://localhost:8000/docs
- OpenAPI spec (JSON): http://localhost:8000/openapi.json

## Tests and lint

Database tests need a **throwaway** PostgreSQL database whose name contains `test` (every
test empties the tables). Set `TEST_DATABASE_URL` in `.env` or your shell. Easiest options:

- Docker: `docker run -d --name paysplit-test-db -e POSTGRES_USER=paysplit -e POSTGRES_PASSWORD=paysplit -e POSTGRES_DB=paysplit_test -p 5432:5432 postgres:16`
  then `TEST_DATABASE_URL=postgresql://paysplit:paysplit@localhost:5432/paysplit_test`
- Neon: create a separate database named `paysplit_test` (Neon console > Databases > New database) and use its connection string. **Never** your main database.

```bash
pytest            # all tests (database tests are skipped with a message if TEST_DATABASE_URL is missing)
ruff check .      # lint
ruff format .     # auto-format
```

## Smoke test against the live API

`scripts/smoke_test.py` runs the main flow against any running deployment with the real sandboxes
and checks every step (19 checks):

sign up → verify email → profile → **rules can't be activated before KYC** → Didit KYC (sandbox result
forced to Approved, signed webhook) → Flutterwave salary account → wallets, beneficiary (real
name lookup) and the PRD rules → admin pay-in of ₦250,000 (Idempotency-Key replayed) → credited once
→ **automatic split exactly like the PRD example** (Rent ₦100,000, Mum ₦62,500 pending transfer,
Car skipped with requested ₦120,000 / available ₦87,500, Emergency ₦25,000, ₦62,500 left) →
**the same pay-in webhook replayed** (Flutterwave `resend-hook` + a signed copy): `duplicate`, still one
payment and one split → history, balances, dashboard → ledger integrity.

```bash
python scripts/smoke_test.py --base-url https://paysplit-api-m3xg.onrender.com --email you+smoke1@gmail.com
```

It pauses for you to paste the **verification code** from the email (use a new address each run;
Gmail `+` addresses work). **Copy, don't open**: opening the link in a browser uses the token. The
script also accepts the full link, including Brevo's long click-tracking link (it follows the
redirects itself and reads `token=` without opening the PaySplit page), and if the email was already
verified it simply signs in. It reads `DIDIT_API_KEY`, `SMOKE_ADMIN_EMAIL`, `SMOKE_ADMIN_PASSWORD` and,
optionally, `FLUTTERWAVE_SECRET_KEY` / `FLUTTERWAVE_SECRET_HASH` (for the replay) from your
environment or `.env`; it asks for the admin login if missing and never prints secrets. A log
without tokens is written to `smoke-test-<time>.log`. Afterwards,
`python scripts/webhook_report.py` (read-only, against the database) shows each payment counted once.

## Demo data

```bash
python scripts/create_admin.py --email you@example.com --first-name Ada --last-name Obi   # the only way to make an admin
python scripts/seed_demo.py --base-url https://paysplit-api-m3xg.onrender.com --email you+demo@gmail.com --signup
```

`seed_demo.py` goes through the API (same validation and audit log as a real user): profile,
expected salary day, wallets Rent / Car / Emergency, beneficiary Mum (Access Bank 044 / 0690000031,
Flutterwave's test account) and the four PRD rules as drafts. Running it again changes nothing.
KYC, the salary account and the pay-in stay live in the demo.

## Sandbox risk check

```bash
python scripts/sandbox_check.py               # every provider
python scripts/sandbox_check.py flutterwave   # or just one (flutterwave, didit, paystack)
```

Calls the real sandboxes and prints only statuses (never keys). Results and what they mean:
[`docs/stage-0-risk-check.md`](docs/stage-0-risk-check.md).

## Approach

- **Money** is always integer kobo with an explicit currency; floats are never used.
- **Providers sit behind interfaces** (`app/providers/`): `VerificationProvider`,
  `PaymentProvider`, normalized statuses and a region router. The split engine, ledger and
  scheduler never import a provider; `tests/test_architecture.py` enforces it.
- **Webhooks** are verified before anything else happens (Didit: HMAC-SHA256 over the body;
  Flutterwave: the secret `verif-hash`), and the body is only a hint: the result is re-read from the
  provider. Each event is recorded once (unique provider + event key); repeats answer `duplicate`.
  Only a wrong signature is rejected; a signed event we can't act on is recorded as `unmatched` and
  answered 200, so the provider stops retrying it.
- **Errors** share one shape: `{"error": {"code", "message", "details", "request_id"}}`.
- **Auth**: short-lived JWT access tokens are checked against a server-side session on every
  request, so sign-out is instant; refresh tokens rotate and a re-used one ends the session.
  Answers never reveal whether an email has an account. Admins are a separate table with
  their own token audience and are created only from the command line.
- **Ledger**: every movement is a balanced double-entry transaction with a unique reference;
  balances are always summed from entries, never stored. PostgreSQL refuses edits, deletes,
  unbalanced transactions and duplicate references; postings lock accounts in a fixed order so
  parallel requests can't overspend. Corrections are reversal transactions.
- **Wallets** are archived, not deleted, and can't be archived while they hold money.
- **Onboarding + KYC**: profile (country + mobile number validated for that country, stored in
  E.164), then BVN-or-NIN + liveness on Didit's hosted page. PaySplit never sees or stores the
  identity number. Results arrive by signed webhook (stored once per event; late, duplicate and
  out-of-order events can't move a decided status back) or by `POST /v1/kyc/refresh`. Until KYC is
  approved, configuration works but every money action answers `403 kyc_required`, enforced on
  the server. Tiered limits (unverified vs verified) are in `app/services/limits.py`.
  Guide: [`docs/kyc.md`](docs/kyc.md).
- **Beneficiaries**: the account holder's name is looked up before saving (Flutterwave first,
  Paystack as fallback) and cached so each bank account is looked up once. If no provider can
  answer, the beneficiary is saved as `unverified` and its rule can't be activated until the
  name is verified. Account numbers are masked in every response and never logged; changing
  them is refused while an active rule pays that beneficiary.
- **Split rules**: one per wallet or beneficiary (database-enforced), fixed kobo or percentage
  in basis points (2500 = 25%), priority 1-10. Drafts are allowed before KYC; activation needs
  KYC approval plus an explicit `confirm: true`, and active percentages can't exceed 100%.
  Guide: [`docs/split-rules.md`](docs/split-rules.md).
- **Salary account + pay-ins**: each verified user gets a Flutterwave static virtual account,
  created with the BVN/NIN read from Didit at that moment (never stored). A pay-in webhook is only
  a hint: the payment is credited after Flutterwave's verify API confirms it, with the amount
  Flutterwave reports, exactly once (advisory lock + unique indexes + unique ledger reference).
  Provider fees go to their own ledger account. Admins can start a real test pay-in
  (`POST /v1/admin/salary-payins`, Idempotency-Key required) that goes through the same path.
- **Splits**: a confirmed salary runs the active rules once (database-enforced), in priority order;
  percentages use the original salary, rounded down; a rule that can't be fully funded is skipped,
  never partly paid; the rest stays in the salary account. One run = one database transaction.
  Run Now is preview first, then confirm with the preview's token. Beneficiary money is set aside
  for the payout. Guide: [`docs/splits.md`](docs/splits.md).
- **Payouts**: each beneficiary allocation becomes a transfer instruction with a unique reference,
  sent through Flutterwave (transfer calls only, through the Fixie static-IP proxy). Every send and
  status check is recorded; an unclear answer is checked with Flutterwave before any retry; a
  resend while unsure reuses the same reference so nobody is paid twice; at most 3 attempts, then a
  reversal returns the money. Webhooks are re-checked with Flutterwave and can't move a final
  status back. Guide: [`docs/payouts.md`](docs/payouts.md).
- **Scheduler**: an external schedule calls a protected tick endpoint every 10 minutes (Render free
  has no cron and sleeps); each job runs once per period (unique job + period, with a lease) and
  catches up after missed ticks: missed splits, pay-in and payout reconciliation, a daily ledger
  check, upcoming-split reminders, the monthly summary. Guide: [`docs/scheduler.md`](docs/scheduler.md).
- **History and statements** are views of the ledger, so they can't disagree with balances
  (CSV/PDF statements with opening, running and closing balance; receipts for successful transfers).
- **Admin**: separate tokens and table, created only by a CLI script; read views of users, salary
  transactions, split runs and payouts; test pay-ins only with test keys.
- **Notifications**: in-app list plus an email outbox with retries; security notices always send,
  the rest follow the user's preferences.
- **Audit log** rows are written in the same transaction as the action, and a database
  trigger forbids changing or deleting them.
- **Secrets** come only from environment variables, are typed as `SecretStr` so they don't
  print, and a log processor redacts sensitive fields (passwords, tokens, BVN/NIN, account numbers).

## Project layout

```
app/
  main.py              FastAPI app (entry point: uvicorn app.main:app)
  api/                 HTTP routes (health, webhooks, auth, admin, me/profile/salary date, kyc, wallets, beneficiaries, split rules, salary account, admin pay-ins, splits, payouts) + deps.py
  core/                settings, logging, errors, middleware, security (passwords/JWT), rate limiting
  db/                  database engine, sessions, model base class
  models/              database tables (users, auth, audit log, ledger, wallets, KYC, webhook events, beneficiaries, split rules, salary accounts, salary payments, split executions, payouts + attempts)
  schemas/             request/response shapes (validation rules live here)
  services/            business logic (auth, ledger, wallets, profile, kyc, eligibility, limits, banks, beneficiaries, split rules, salary accounts, pay-ins, split planner + engine, payouts); no HTTP code
  providers/           ports (interfaces), normalized types, region router, adapters (Didit, Flutterwave, Paystack, Brevo)
migrations/            Alembic database migrations
scripts/               create_admin.py, seed_demo.py, smoke_test.py (live end-to-end), webhook_report.py (read-only exactly-once report),
                       export_api_docs.py (OpenAPI + Postman), sandbox_check.py, kyc_simulate.py, transfer_check.py
tests/                 pytest suite
docs/                  decisions log, one guide per feature, openapi.json, postman/, api-examples.md, demo-script.md
prompts/               the prompt used for each build stage
render.yaml            Render deploy config
```

## Deploy

Step-by-step Render guide: [`docs/deploy-render.md`](docs/deploy-render.md).
Testing webhooks on your laptop with ngrok: [`docs/local-webhooks.md`](docs/local-webhooks.md).

## Known limitations

- **Live transfers to beneficiaries (as of Dec 9):** Flutterwave's v3 test account refuses
  transfers (`HTTP 400 "merchant is not enabled to make transfers."`, an account setting; a support
  request is open). PaySplit records each attempt, retries twice with new references, then returns
  the money to the salary account with a reversal entry, and the ledger still balances. A v4
  developer-sandbox route exists behind `FLUTTERWAVE_PAYOUT_API`. The success path is covered by
  tests that play Flutterwave's documented answers. Details: [`docs/payouts.md`](docs/payouts.md).
- **Didit sandbox simulation returns no BVN/NIN**, which Flutterwave needs for a virtual account, so
  with test keys only an opt-in `SANDBOX_TEST_NIN` is used and labelled `sandbox_identity: true`.
  Live keys never use it.
- **Admin pay-ins** use a Flutterwave test bank-transfer charge, because test mode can't send money
  into a static virtual account.
- **Scheduler timing** depends on the external schedule (GitHub Actions cron can run late; see
  [`docs/scheduler.md`](docs/scheduler.md) for the cron-job.org fallback). Every job catches up.

## Roadmap

All stages are built (0–12):

0. Foundation, provider interfaces, CI, deploy config, sandbox risk check
1. Database + auth (sign up, email verification, sessions, password reset, rate limiting, audit log, admin login)
2. Double-entry ledger (kobo) + wallets
3. Profile + KYC via Didit + limits
4. Beneficiaries (account lookup) + split rules + expected salary date
5. Salary collection account + pay-in webhook + admin pay-in
6. Split engine + Run Now + Move to Salary Account (FR-11)
7. Payouts with retries, callbacks and reconciliation
8. Scheduler (missed runs, reconciliation, reminders, monthly summary)
9. History, balances, dashboard, receipts, statements, data export
10. Admin views
11. Notifications (in-app + email)
12. OpenAPI polish, Postman collection, curl examples, seed data, smoke test, demo script

Optional, not built: MFA.
