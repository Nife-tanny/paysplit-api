# Decision log

Each entry: date, decision, why, alternatives considered. Newest last.
This log feeds the tool-choice writeup.

---

## 2026-12-09 — Language and framework: Python + FastAPI
- **Decision**: Python 3.13 with FastAPI for the whole backend (API, engine, scripts, tests).
- **Why**: Nife knows Python basics; FastAPI validates every request from type hints (Pydantic) and generates the OpenAPI spec automatically, which the brief requires and the frontend teams consume.
- **Alternatives**: Django REST Framework (heavier, more magic to explain); Go (Nife knows basics, but slower to build auth/ORM/migrations in 3 days); Node/TypeScript (excluded by project rule).

## 2026-12-09 — Hosting: Render free web service
- **Decision**: Render free web service in the Frankfurt region, defined in `render.yaml` (a "Blueprint").
- **Why**: free, runs a normal long-lived Python server (needed for webhooks), deploys from GitHub on every push, and Frankfurt is the same AWS region as the Neon database (eu-central-1) and the closest Render region to Lagos.
- **Trade-offs we design around**: sleeps after 15 idle minutes (~1 minute to wake), no free cron jobs, no outbound SMTP, no pre-deploy command, ephemeral disk.
- **Alternatives**: Vercel (serverless functions: no long-running process, awkward for webhooks and scheduling); Railway (free tier is a small one-off credit); Fly.io (needs a card).

## 2026-12-09 — Keep-alive and scheduling trigger: GitHub Actions cron
- **Decision**: a scheduled GitHub Actions workflow pings `/health` every 10 minutes (`.github/workflows/keepalive.yml`). Stage 8 will use the same mechanism to call a protected scheduler endpoint.
- **Why**: Render's free plan has no cron jobs, and a sleeping service can miss Didit webhooks (5 s timeout, only 2 retries). One always-on service uses ~744 of the 750 free hours a month. GitHub Actions is free for public repos.
- **Caveat**: GitHub cron can run a few minutes late; it only runs from `main`. The scheduler (stage 8) must therefore be safe to run late or twice (idempotent).
- **Alternatives**: UptimeRobot/cron-job.org (another account to manage, and they can't call an authenticated endpoint as cleanly); an in-process scheduler alone (stops when the instance sleeps).

## 2026-12-09 — Email: Brevo over its HTTPS API (not SMTP)
- **Decision**: send email through Brevo's REST API.
- **Why**: Render's free plan blocks outbound SMTP ports 25, 465 and 587.
- **Risk**: the sender is a Gmail address, which Brevo flags as not DMARC-compliant; stage 1 must confirm a real email arrives (check spam). Fallback: Mailtrap email-testing sandbox (on the Scope's list).

## 2026-12-09 — KYC provider: Didit
- **Decision**: Didit (sandbox application), session-based: our API creates a session, the user does BVN/NIN + liveness on Didit's hosted page, the result comes back by signed webhook.
- **Why**: on the Scope's provider list, has a free sandbox, supports Nigerian NIMC/NIBSS lookups plus liveness, and PaySplit never handles raw BVN/NIN or face images (smaller security and privacy surface).
- **Alternatives tried first**: Dojah and Prembly both required a business email at signup, which Nife doesn't have.
- **Verified**: stage 0 created a real sandbox session via the API ($0 balance; Didit's docs say sandbox sessions are not charged).

## 2026-12-09 — Provider-agnostic design (ports and adapters)
- **Decision**: `VerificationProvider` and `PaymentProvider` abstract classes (`app/providers/verification.py`, `payments.py`), normalized types (`types.py`), a `RegionRouter`, and one wiring file (`registry.py`). A test (`tests/test_architecture.py`) fails the build if code outside `app/providers/` imports an adapter.
- **Why**: Scope Appendix B grades this, and the payment provider question below shows its value: switching providers touches one adapter, not the split engine or ledger.
- **Normalized statuses**: provider-level KYC `pending / in_review / approved / rejected`; transfers `pending / success / failed / retrying` (success and failed are final). The PRD's user-facing KYC statuses (Not started, In progress, Pending review, Action required, Approved, Rejected, Re-verification required) are derived from these in stage 3.

## 2026-12-09 — Webhook security
- **Decision**: verify every webhook's HMAC signature over the raw body before reading it (Paystack: HMAC-SHA512 with the secret key in `x-paystack-signature`; Didit: HMAC-SHA256 `X-Signature-V2` over canonical JSON, falling back to `X-Signature` over raw bytes, plus a 5-minute timestamp window against replays). Didit's deprecated `X-Signature-Simple` is refused because it doesn't cover the decision. Missing secret → `503` (provider retries later) instead of `401` (provider gives up).
- **Why**: the webhook URLs are public; without signatures anyone could post a fake "salary received" event.

## 2026-12-09 — Consistent errors, request IDs and log redaction
- **Decision**: one error shape `{"error": {code, message, details, request_id}}`; every response carries `X-Request-ID`; logs are JSON and a redaction step hides any field that looks sensitive (password, token, bvn, nin, account_number, ...). Validation errors never echo submitted values back.
- **Why**: a frontend team can handle every error with one code path; one ID ties a user's error to the exact log lines; PII and secrets never reach logs, even by accident.

## 2026-12-09 — OPEN: payment provider for salary accounts and payouts (needs Nife)
- **Finding**: Nife's Paystack account is a "starter" (unregistered) business. In **test mode** it returns `Dedicated NUBAN is not available for your business` for dedicated virtual accounts and `You cannot initiate third party payouts as a starter business` for transfers. Bank list, account lookup, transfer recipients and test-card pay-ins do work. Paystack only enables transfers for registered (CAC) businesses (Paystack support article "Why can't I find the Transfers option"), and DVA activation is a support request (reported 1–3 business days).
- **Options**:
  1. **Flutterwave test mode** for salary accounts and payouts (recommended). On the Scope's list. Its test mode documents transfers with forced outcomes (reference suffix `_PMCK` = success, `_PMCK_ST_F` = failed, adjustable delay), which is ideal to demo retries and reconciliation. Unknown until Nife signs up: whether test mode needs business verification, whether virtual accounts work on Nife's account, and IP whitelisting for transfers. Nife signs up and adds `FLUTTERWAVE_SECRET_KEY` etc.; we re-run the risk check before building on it.
  2. **Ask Paystack support** to enable DVA and transfers in test mode. Free to try in parallel, but may not arrive before the deadline.
  3. **Paystack only, with a documented gap**: salary pay-ins via Paystack test charges (real signed webhooks), payouts recorded but not sent. Breaks the brief's "real integrations" rule for transfers, so not recommended.
- **Status**: waiting for Nife's choice. Stages 1–2 don't depend on it.
