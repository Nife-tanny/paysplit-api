# PaySplit API

PaySplit routes a user's **confirmed** salary into savings **wallets** and external
**beneficiaries**, following split rules the user sets. This repository is the backend:
a documented REST API plus the engine behind it (verification, split engine, double-entry
ledger, scheduler, payments). There is no UI.

Built for the Talent Nation backend assessment. Source of truth: PRD v1.2, the Project
Scope and the Backend role brief.

> **Status: stage 6 (split engine + Run Now).** Done so far: auth and sessions (stage 1), a
> double-entry ledger in kobo and wallets (stage 2), profile + KYC through Didit with tiered limits
> (stage 3), beneficiaries with account-name lookup, split rules and the expected salary date
> (stage 4), and a Flutterwave salary account per verified user with verified, exactly-once pay-ins
> and an admin test pay-in (stage 5), and the split engine with Run Now and Move to Salary Account
> (stage 6). Payouts to beneficiaries follow (see the roadmap below).
> Guides: [`docs/auth.md`](docs/auth.md), [`docs/ledger.md`](docs/ledger.md), [`docs/kyc.md`](docs/kyc.md),
> [`docs/split-rules.md`](docs/split-rules.md).

## Tech stack

| Concern | Choice |
|---------|--------|
| Language / framework | Python 3.13, FastAPI (OpenAPI generated from code) |
| Database | PostgreSQL on Neon, SQLAlchemy 2 + psycopg 3, Alembic migrations |
| Auth | Argon2id passwords, JWT access tokens (15 min) + rotating refresh tokens, server-side sessions |
| KYC | Didit sandbox (BVN/NIN lookup + liveness on Didit's hosted page) |
| Payments | Flutterwave test mode for salary (virtual) accounts and payouts; Paystack test mode possibly for account-name lookup (see `docs/decisions.md`) |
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

## Sandbox risk check

```bash
python scripts/sandbox_check.py            # Paystack + Didit
python scripts/sandbox_check.py paystack   # or just one provider
```

Calls the real sandboxes and prints only statuses (never keys). Results and what they mean:
[`docs/stage-0-risk-check.md`](docs/stage-0-risk-check.md).

## Approach (so far)

- **Money** is always integer kobo with an explicit currency; floats are never used.
- **Providers sit behind interfaces** (`app/providers/`): `VerificationProvider`,
  `PaymentProvider`, normalized statuses and a region router. The split engine, ledger and
  scheduler never import a provider; `tests/test_architecture.py` enforces it.
- **Webhooks** are verified by HMAC signature over the raw body before anything else happens.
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
scripts/               sandbox_check.py (real sandbox calls), create_admin.py, kyc_simulate.py (sandbox KYC result), transfer_check.py (one real test transfer via Fixie)
tests/                 pytest suite
docs/                  decisions log, risk check, deploy and webhook guides
prompts/               the prompt used for each build stage
render.yaml            Render deploy config
```

## Deploy

Step-by-step Render guide: [`docs/deploy-render.md`](docs/deploy-render.md).
Testing webhooks on your laptop with ngrok: [`docs/local-webhooks.md`](docs/local-webhooks.md).

## Roadmap

0. Foundation, provider interfaces, CI, deploy config, sandbox risk check
1. Database + auth (sign up, email verification, sessions, password reset, rate limiting, audit log, admin login)
2. Double-entry ledger (kobo) + wallets
3. Profile + KYC via Didit + limits
4. Beneficiaries (account lookup) + split rules + expected salary date
5. Salary collection account + pay-in webhook + admin pay-in
6. Split engine + Run Now + Move to Salary Account (FR-11)
7. Payouts with retries, callbacks and reconciliation ← *this stage*
8. Scheduler (missed runs, reconciliation, reminders, monthly summary)
9. History, balances, dashboard, receipts, statements, data export
10. Admin views
11. Notifications (in-app + email)
12. OpenAPI polish, Postman collection, seed data
