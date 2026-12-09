# PaySplit API

PaySplit routes a user's **confirmed** salary into savings **wallets** and external
**beneficiaries**, following split rules the user sets. This repository is the backend:
a documented REST API plus the engine behind it (verification, split engine, double-entry
ledger, scheduler, payments). There is no UI.

Built for the Talent Nation backend assessment. Source of truth: PRD v1.2, the Project
Scope and the Backend role brief.

> **Status: stage 0 (foundation).** Health check, provider interfaces, signed webhook
> receivers, CI and deploy config are in place. Auth, ledger and the money flow follow in
> later stages (see the roadmap below).

## Tech stack

| Concern | Choice |
|---------|--------|
| Language / framework | Python 3.13, FastAPI (OpenAPI generated from code) |
| Database | PostgreSQL on Neon (from stage 1) |
| KYC | Didit sandbox (BVN/NIN lookup + liveness on Didit's hosted page) |
| Payments | Paystack test mode (provider for payouts and salary accounts is an open decision, see `docs/decisions.md`) |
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
uvicorn app.main:app --reload --port 8000
```

- Health check: http://localhost:8000/health
- Interactive API docs (Swagger UI): http://localhost:8000/docs
- OpenAPI spec (JSON): http://localhost:8000/openapi.json

## Tests and lint

```bash
pytest            # all tests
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
- **Secrets** come only from environment variables, are typed as `SecretStr` so they don't
  print, and a log processor redacts sensitive fields (passwords, tokens, BVN/NIN, account numbers).

## Project layout

```
app/
  main.py              FastAPI app (entry point: uvicorn app.main:app)
  api/                 HTTP routes (health, webhooks)
  core/                settings, logging, errors, middleware
  providers/           ports (interfaces), normalized types, region router, adapters
scripts/               sandbox_check.py (real sandbox calls)
tests/                 pytest suite
docs/                  decisions log, risk check, deploy and webhook guides
prompts/               the prompt used for each build stage
render.yaml            Render deploy config
```

## Deploy

Step-by-step Render guide: [`docs/deploy-render.md`](docs/deploy-render.md).
Testing webhooks on your laptop with ngrok: [`docs/local-webhooks.md`](docs/local-webhooks.md).

## Roadmap

0. Foundation, provider interfaces, CI, deploy config, sandbox risk check ← *this stage*
1. Database + auth (sign up, email verification, sessions, password reset, rate limiting, audit log, admin login)
2. Double-entry ledger (kobo) + wallets
3. Profile + KYC via Didit + limits
4. Beneficiaries (account lookup) + split rules + expected salary date
5. Salary collection account + pay-in webhook + admin pay-in
6. Split engine + Run Now
7. Payouts with retries, callbacks and reconciliation
8. Scheduler (missed runs, reconciliation, reminders, monthly summary)
9. History, balances, dashboard, receipts, statements, data export
10. Admin views
11. Notifications (in-app + email)
12. OpenAPI polish, Postman collection, seed data
