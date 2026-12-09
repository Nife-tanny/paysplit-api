# Stage 0 thread prompt: foundation and sandbox risk checks

## Goal
Lay the foundation every later stage builds on (repo structure, settings, logging, errors,
health check, provider interfaces, CI, Render config) and prove with REAL sandbox calls that
Paystack and Didit can do what PaySplit needs, before we build on them.

## Context
- Source of truth: PRD v1.2, Project Scope (Appendix B: provider-agnostic design), Backend role brief.
- Repo `Nife-tanny/paysplit-api` was empty (README only). Python only.
- Sandbox keys are environment variables: PAYSTACK_SECRET_KEY, PAYSTACK_PUBLIC_KEY, DIDIT_API_KEY,
  DIDIT_WORKFLOW_ID, BREVO_API_KEY, BREVO_SENDER_EMAIL, DATABASE_URL, DATABASE_URL_POOLED.
  Never print, log or commit their values.
- Nife deploys to Render in the morning; this stage prepares config + exact steps.

## In scope
- FastAPI app skeleton: settings (secrets as SecretStr), JSON logs with PII redaction,
  consistent error format, request IDs, `GET /health`.
- `VerificationProvider` / `PaymentProvider` interfaces, normalized statuses, region router,
  Didit and Paystack adapter stubs, webhook signature verification + probe endpoints.
- Architecture test: core code never imports an adapter.
- GitHub Actions CI (ruff + pytest) and keep-alive cron.
- `render.yaml`, `.env.example`, deploy guide, ngrok guide, decision log, README.
- `scripts/sandbox_check.py`: Paystack DVA, account lookup, recipient, transfer, pay-in; Didit session.

## Out of scope
- Database, migrations, auth (stage 1). Ledger (stage 2). Real adapter methods (stages 3–7).
- Deploying (Nife does it). Webhook end-to-end checks (need the deployed URL).

## Acceptance criteria
- `GET /health` returns 200 without touching secrets or the database.
- Errors use one shape; validation errors never echo input; 500s hide internals.
- Webhooks with missing, wrong or tampered signatures are rejected (FR-26, NFR 11.2 groundwork).
- Provider statuses normalized per Scope Appendix B; FR-04/FR-05 status mapping prepared for Didit.
- Architecture test enforces Appendix B ("core never imports a provider SDK").
- Risk check results recorded, with a fallback proposal for anything blocked.

## Definition of done
- All tests pass locally and in CI (show counts).
- App started and endpoints called (show requests and responses).
- Each acceptance criterion marked met / not met.
- Deployed check marked pending (Nife deploys in the morning).
- docs/decisions.md and OpenAPI descriptions updated.
