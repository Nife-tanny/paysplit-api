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

---

# Stage 1: database + auth

## 2026-12-09 — Database access: SQLAlchemy 2 (sync) + psycopg 3 + Alembic migrations
- **Decision**: SQLAlchemy 2 ORM in plain (synchronous) style, the psycopg 3 driver, and Alembic for migrations. The running app connects through Neon's pooler (`DATABASE_URL_POOLED`); migrations use the direct connection (`DATABASE_URL`).
- **Why**: SQLAlchemy is the standard Python ORM and gives us row locks (`SELECT ... FOR UPDATE`), unique constraints and transactions, which money code needs. Sync code is easier to read and explain than async; FastAPI runs sync endpoints in a thread pool, which is plenty for this load. A **migration** is a versioned script that changes the database structure; Alembic records which ones have run, so every environment gets the same schema.
- **Detail**: Neon's pooler (PgBouncer) shares server connections between clients, so psycopg's automatic prepared statements are switched off (`prepare_threshold=None`). Migrations go direct because DDL and schema locks should not pass through a pooler.
- **Alternatives**: async SQLAlchemy + asyncpg (faster under heavy load, more concepts to learn); SQLModel (thin layer over SQLAlchemy, less documentation for locking); Django ORM (would mean Django).

## 2026-12-09 — Migrations run when the app starts
- **Decision**: Render's start command is `alembic upgrade head && uvicorn ...`.
- **Why**: Render's free plan has no pre-deploy command. Running already-applied migrations is a no-op, and if a migration fails the new version doesn't start, so Render keeps the old one live. With several instances you would move this to a separate release step.

## 2026-12-09 — Passwords: Argon2id
- **Decision**: hash passwords with Argon2id (`argon2-cffi`, RFC 9106 default parameters).
- **Why**: OWASP's first recommendation; deliberately slow and memory-hard with a random salt per password, so a leaked table is very expensive to crack.
- **Alternatives**: bcrypt (fine, but truncates at 72 bytes); PBKDF2 (weaker against GPUs).
- **Password rules** (FR-01 "displayed and enforced"): 8–128 characters with an uppercase letter, a lowercase letter and a number. Published in the OpenAPI descriptions and in the 422 error message.

## 2026-12-09 — Tokens: short JWT access token + rotating opaque refresh token + server-side session
- **Decision**: sign-in creates a row in `auth_sessions` and returns (1) an **access token**: a JWT (a signed, tamper-proof note: "user X, session Y, valid until Z"), HS256, 15 minutes; and (2) a **refresh token**: a random 256-bit string, stored only as a SHA-256 hash, valid for the session's life (30 days for customers, 12 hours for admins). Every protected request checks that the session in the JWT still exists and isn't revoked. Each refresh **rotates** the refresh token; presenting an already-replaced one means it was copied, so the whole session is revoked and audited (`auth.refresh_token_reuse_detected`).
- **Why**: the brief and project rules ask for revocable sessions. A pure JWT can't be cancelled before it expires; the session check makes sign-out, "sign out that device" and password changes take effect immediately. Rotation + reuse detection limits the damage of a stolen refresh token.
- **Deviation from "JWT refresh tokens"**: the refresh token is opaque, not a JWT. It has to be looked up in the database anyway to be revocable, so a JWT would add nothing but size and a second thing to validate.
- **Alternatives**: JWT-only (not revocable); cookie sessions (the API serves web AND mobile clients, bearer tokens work for both); RS256 (useful when other services verify our tokens; here only this API does).
- **Known trade-off**: if a client fires two refreshes with the same token at the same moment, one succeeds and the other is treated as reuse, ending the session. Clients should refresh once at a time.

## 2026-12-09 — Email verification before sign-in
- **Decision**: sign-up creates an unverified account and emails a single-use link (24 hours). Sign-in returns `403 email_not_verified` until the link is used. The link is a `GET /v1/auth/verify-email?token=...` so it works without a frontend; `POST` with the token in the body is there for app clients. Tokens are stored as SHA-256 hashes; using one link invalidates the others.
- **Why**: FR-01 ("cannot proceed to profile setup until verified"). Blocking sign-in is the simplest way for the backend to enforce it: no token, no access.
- **Note**: some email security scanners open links automatically. For verification that is harmless (it still proves the address receives mail). Password reset therefore uses a code the user submits with `POST`, never a link that acts on `GET`.

## 2026-12-09 — No account enumeration
- **Decision**: sign-up, resend-verification and forgot-password give the same answer whether or not the email has an account. Sign-in says "Invalid email or password" for both cases and spends the same Argon2 time on unknown emails. On duplicate sign-up the real owner is emailed ("someone tried to sign up with your email").
- **Why**: otherwise the API tells an attacker which emails use PaySplit (useful for phishing and password-stuffing). FR-01 "duplicate registration attempts must be handled safely".
- **Accepted gap**: the account-locked message only appears for real accounts after 5 wrong passwords.

## 2026-12-09 — Rate limiting, account lockout, per-account email caps
- **Decision**: three layers. (1) An in-memory sliding-window limiter per client IP on every sensitive endpoint (e.g. login 10/min, sign-up 10/hour, forgot-password 5/hour, admin login 5/min), answering `429` with `Retry-After`. (2) Account lockout: 5 wrong passwords in a row lock sign-in for 15 minutes. (3) At most 3 verification or reset emails per account per hour, counted in the database.
- **Why**: stops password guessing and email bombing (Scope: "rate limiting & abuse protection").
- **Limitations**: in-memory counts are per process and reset on restart, correct for our single Render instance; with several instances they would move to Redis. Lockout can be abused to lock someone out for 15 minutes; it never deletes anything and the owner can still reset the password.
- **Client IP**: uvicorn takes the client IP from `X-Forwarded-For`. If Render's edge appends to a client-supplied header instead of replacing it, the per-IP limit could be dodged by faking that header. Morning check after deploy (see `docs/deploy-render.md`); if it's spoofable, set `CLIENT_IP_HEADER` to the edge's trusted header. Layers 2 and 3 don't depend on the IP.

## 2026-12-09 — Admins: separate table, separate token audience, created only by CLI
- **Decision**: `admins` is its own table. Admin tokens carry audience `paysplit:admin`, customer tokens `paysplit:user`; each side refuses the other's tokens (`403`). There is no endpoint that creates an admin: `scripts/create_admin.py` does, run by someone who has the database URL. Admin sessions last 12 hours and admin login is limited to 5 attempts a minute per IP.
- **Why**: FR-29 ("customer accounts cannot access admin functionality"), project rule "admins never by public sign-up". With a `role` column on one table, a single bug could promote a customer; separate tables and audiences make that structurally impossible.
- **Alternatives**: a `role` column (simpler, weaker isolation); a separate admin service (overkill).
- **Render note**: the free plan has no shell, so the script is run from Nife's computer with `DATABASE_URL` pointing at Neon.

## 2026-12-09 — Audit log: append-only, same transaction as the action
- **Decision**: `audit_logs` rows (actor, action, target, IP, request id, non-PII details) are written in the same database transaction as the action they describe. A PostgreSQL trigger rejects every `UPDATE` and `DELETE` on the table.
- **Why**: an action and its record are saved together or not at all, and history can't be rewritten even by buggy code. The same trigger function will protect the ledger in stage 2.
- **Logged so far**: sign-up (and duplicates), email verified, verification resent, login success/failure, account locked, session revoked, refresh-token reuse, password reset requested/completed, password changed/failed change, admin created.

## 2026-12-09 — Email delivery: Brevo works (confirmed in the inbox)
- **Result**: Brevo's API accepted the test email and the real verification email sent by the app, and Brevo's event log reports both as **delivered** (accepted by the receiving mail server). "Delivered" doesn't say inbox vs spam: the sender is a Gmail address, which Brevo flags as not DMARC-compliant, so Gmail may file it as spam. **Confirmed by Nife (Dec 9): all 5 test emails landed in the Gmail inbox, not spam.** No fallback needed.
- **Fallback kept in reserve**: Mailtrap's email-testing sandbox (on the Scope's list) would only need a new adapter behind the `EmailSender` port (`app/providers/email.py`) and a change in `registry.py`.
- **Detail**: emails are sent in a background task after the response, so a slow or failing provider doesn't slow down or break sign-up; failures are logged (template + reason, never the address) and the user can request another email.

## 2026-12-09 — Keep tokens and personal data out of logs
- **Decision**: uvicorn's access log is turned off (`--no-access-log`); our middleware logs one line per request with the path only (no query string), status and duration. The redaction list now also hides any field whose name contains `email` or `phone`.
- **Why**: the verification link carries its token in the query string, and uvicorn's access log would have written it to Render's logs.

## 2026-12-09 — Tests run against real PostgreSQL
- **Decision**: database tests use `TEST_DATABASE_URL` (local Postgres or a throwaway database; GitHub Actions starts a Postgres service container). The suite runs every migration down and up once, then empties the tables before each test. It refuses to run if the database name doesn't contain `test`, never falls back to `DATABASE_URL`, and never reads `.env` for anything else.
- **Why**: locking, unique constraints, the audit trigger and JSONB are PostgreSQL behaviour; SQLite would give false confidence. Concurrency tests (5 simultaneous duplicate sign-ups, 5 simultaneous refreshes with one token) need a real database.

## 2026-12-09 — Account-name lookup gets its own port (AccountNameResolver), Paystack for now
- **Decision** (Nife, Dec 9 morning): beneficiary account lookup (FR-12) sits behind its own small interface, `AccountNameResolver` (`app/providers/account_lookup.py`), separate from `PaymentProvider`. Adapters: `PaystackAccountNameResolver` (active) and `FlutterwaveAccountNameResolver` (ready). One setting switches them: `ACCOUNT_LOOKUP_PROVIDER=paystack|flutterwave` (default `paystack`).
- **Why**: Flutterwave pays out, but its test-mode lookup fails: `POST /v3/accounts/resolve` waits ~27 s and returns `503 {"status":"error","message":"An error occurred. Please contact support","data":null}` (Dec 9, ~4 AM and again ~9:30 AM Lagos, 5 attempts). Paystack's lookup works. A separate port means payouts and lookup can use different providers, and switching back is a config change, not a code change.
- **Lookup failures are split in two**: `AccountNotFound` (provider checked: the account doesn't exist → user fixes the number) vs `AccountLookupUnavailable` (outage, timeout, daily limit → "try again later"). A provider outage must never tell the user their correct account number is wrong.
- **Demo beneficiary account**: Access Bank `044` / `0690000031`. It is Flutterwave's documented "successful transfer" test account, and Flutterwave returned its holder name ("Forrest Green") once on Dec 9 when we created a Flutterwave beneficiary for it.
  - Verified: Flutterwave knows this account (name returned once).
  - **Not yet verified**: (1) Paystack lookup of `044/0690000031`: Paystack test mode allows only **3 lookups a day on real bank codes** and the Dec 9 quota was used by the stage 0 checks; (2) a Flutterwave transfer to it: blocked until IP whitelisting is on. Retest: `python scripts/sandbox_check.py lookup` (uses 1 of the 3 daily Paystack lookups).
  - Paystack's unlimited fake test bank `001` is not usable for the demo, because Flutterwave can't pay a bank that doesn't exist.
- **Consequence for stage 4**: store each successful lookup on the beneficiary, never look up the same account twice, and never call the real lookup in automated tests. Budget the demo to at most 1–2 live "add beneficiary" lookups per day.
- **Alternatives**: keep lookup inside `PaymentProvider` (would force lookup and payouts onto the same provider); skip lookup (FR-12 requires it where supported); use Flutterwave's beneficiary creation as a lookup (it returned the name once, then also failed with 503).
