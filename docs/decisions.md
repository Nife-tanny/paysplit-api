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

## 2026-12-09 — Payment provider: Flutterwave (test mode) for salary accounts and payouts
- **Decision** (Nife, Dec 9, ~3:50 AM Lagos): use **Flutterwave test mode** for both dedicated salary (virtual) accounts and payouts, behind the `PaymentProvider` adapter. Paystack is no longer the payment rail for these.
- **Why**: Nife's Paystack account is a "starter" (unregistered) business, and Paystack refuses both features **even in test mode**. Paystack only enables transfers for registered (CAC) businesses, and DVA activation is a support request (reported 1–3 business days), too slow for the deadline. Flutterwave is on the Scope's provider list and its test mode allows both.
- **Exact Paystack responses** (test mode, re-captured Dec 9 2026 ~3:50 AM Lagos):
  - `POST /dedicated_account` with `preferred_bank: "test-bank"` → **HTTP 403**
    ```json
    {"status": false, "message": "Dedicated NUBAN is not available for your business", "meta": {"nextStep": "You can send us an email at support@paystack.com to make a request for the service"}, "type": "api_error", "code": "feature_unavailable"}
    ```
  - `GET /dedicated_account/available_providers` → **HTTP 403**, same body as above.
  - `POST /transfer` (source `balance`, 10000 kobo, to a valid test recipient) → **HTTP 400**
    ```json
    {"status": false, "message": "You cannot initiate third party payouts as a starter business", "meta": {"nextStep": "You'll need to upgrade your business to a Registered Business."}, "type": "api_error", "code": "transfer_unavailable"}
    ```
- **Flutterwave results so far**: see `docs/stage-0-risk-check.md` ("Flutterwave re-check"). Virtual accounts and pay-ins work; transfers need IP whitelisting turned on in the Flutterwave dashboard; account lookup returned 503 in test mode.
- **Alternatives considered**: waiting for Paystack support (too slow; still worth emailing); Paystack only with payouts recorded but not sent (breaks the brief's "real integrations" rule).
- **Still uses Paystack?** Possibly for one thing: account-name lookup (FR-12), which works on Paystack and returned 503 on Flutterwave test mode. Decided in stage 4 after re-testing; the port design allows a different adapter per capability.

## 2026-12-09 — Account-name lookup gets its own port (AccountNameResolver), Paystack for now
- **Decision** (Nife, Dec 9 morning): beneficiary account lookup (FR-12) sits behind its own small interface, `AccountNameResolver` (`app/providers/account_lookup.py`), separate from `PaymentProvider`. Adapters: `PaystackAccountNameResolver` (active) and `FlutterwaveAccountNameResolver` (ready). One setting switches them: `ACCOUNT_LOOKUP_PROVIDER=paystack|flutterwave` (default `paystack`).
- **Why**: Flutterwave pays out, but its test-mode lookup fails: `POST /v3/accounts/resolve` waits ~27 s and returns `503 {"status":"error","message":"An error occurred. Please contact support","data":null}` (Dec 9, ~4 AM and again ~9:30 AM Lagos, 5 attempts). Paystack's lookup works. A separate port means payouts and lookup can use different providers, and switching back is a config change, not a code change.
- **Lookup failures are split in two**: `AccountNotFound` (provider checked: the account doesn't exist → user fixes the number) vs `AccountLookupUnavailable` (outage, timeout, daily limit → "try again later"). A provider outage must never tell the user their correct account number is wrong.
- **Demo beneficiary account**: Access Bank `044` / `0690000031`. It is Flutterwave's documented "successful transfer" test account, and Flutterwave returned its holder name ("Forrest Green") once on Dec 9 when we created a Flutterwave beneficiary for it.
  - Verified: Flutterwave knows this account (name returned once).
  - **Update Dec 9, 1 PM Lagos**: Flutterwave's test lookup recovered. `FlutterwaveAccountNameResolver.resolve("0690000031", "044")` returned **"Forrest Green"**. Flutterwave's lookup was down for at least ~8 hours earlier the same day, so `ACCOUNT_LOOKUP_PROVIDER` stays `paystack` until Nife decides; switching is a one-setting change.
  - **Not yet verified**: (1) Paystack lookup of `044/0690000031`: Paystack test mode allows only **3 lookups a day on real bank codes** and the Dec 9 quota was used by the stage 0 checks; (2) a Flutterwave transfer to it: blocked until IP whitelisting is on. Retest: `python scripts/sandbox_check.py lookup` (uses 1 of the 3 daily Paystack lookups).
  - Paystack's unlimited fake test bank `001` is not usable for the demo, because Flutterwave can't pay a bank that doesn't exist.
- **Consequence for stage 4**: store each successful lookup on the beneficiary, never look up the same account twice, and never call the real lookup in automated tests. Budget the demo to at most 1–2 live "add beneficiary" lookups per day.
- **Alternatives**: keep lookup inside `PaymentProvider` (would force lookup and payouts onto the same provider); skip lookup (FR-12 requires it where supported); use Flutterwave's beneficiary creation as a lookup (it returned the name once, then also failed with 503).
