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
  - **Update Dec 9, 1 PM Lagos**: Flutterwave's test lookup recovered. `FlutterwaveAccountNameResolver.resolve("0690000031", "044")` returned **"Forrest Green"**. Flutterwave's lookup was down for at least ~8 hours earlier the same day, so `ACCOUNT_LOOKUP_PROVIDER` stays `paystack` until Nife decides; switching is a one-setting change.
  - **Update Dec 10, 6:30 AM Lagos** (morning retry Nife asked for): Flutterwave resolved `044/0690000031` to "Forrest Green" again. Paystack answered **not found** for the same account: Paystack's test mode doesn't know Flutterwave's test accounts. So **no single test account passes both lookups**. The demo beneficiary stays `044/0690000031`, verified by Flutterwave, which is the provider that pays it. (Stage 4 later made Flutterwave the primary lookup, with Paystack as fallback; see "Flutterwave first, Paystack fallback" below.)
  - **Not yet verified**: (1) Paystack lookup of `044/0690000031`: Paystack test mode allows only **3 lookups a day on real bank codes** and the Dec 9 quota was used by the stage 0 checks; (2) a Flutterwave transfer to it: blocked until IP whitelisting is on. Retest: `python scripts/sandbox_check.py lookup` (uses 1 of the 3 daily Paystack lookups).
  - Paystack's unlimited fake test bank `001` is not usable for the demo, because Flutterwave can't pay a bank that doesn't exist.
- **Consequence for stage 4**: store each successful lookup on the beneficiary, never look up the same account twice, and never call the real lookup in automated tests. Budget the demo to at most 1–2 live "add beneficiary" lookups per day.
- **Alternatives**: keep lookup inside `PaymentProvider` (would force lookup and payouts onto the same provider); skip lookup (FR-12 requires it where supported); use Flutterwave's beneficiary creation as a lookup (it returned the name once, then also failed with 503).

---

# Stage 2: ledger + wallets

## 2026-12-09 — Double-entry ledger with three tables; balances are never stored
- **Decision**: `ledger_accounts` (buckets of money), `ledger_transactions` (one movement, with a unique `reference`) and `ledger_entries` (the debit and credit lines). A wallet's or salary account's balance is always the sum of its entries; there is no `balance` column anywhere.
- **Accounts**: per user a `user_salary` account (unallocated salary); per wallet a `user_wallet` account; system accounts `provider_cash` (money PaySplit holds at the payment provider, an **asset**) and `payouts_in_transit` (money taken from a user for a bank transfer the provider hasn't confirmed, a **liability**). Users' accounts are liabilities: money PaySplit owes them.
- **Movements** (each has its own `kind`, so history can tell them apart, FR-27): salary receipt = debit provider_cash / credit user_salary; wallet allocation = debit user_salary / credit user_wallet; wallet→salary (FR-11) = the reverse; beneficiary transfer (stage 7) = debit user_salary / credit payouts_in_transit, then on success debit payouts_in_transit / credit provider_cash, or on failure a reversal.
- **Why**: the Scope grades "every movement balanced; balances derived from the ledger, not mutated in place; immutable entries". If balances were a column, one missed update would silently disagree with history. Summing entries can't disagree, by definition.
- **Cost / trade-off**: summing on every read is slower as entries grow. Fine at our scale (indexed by account). The usual next step is a balance snapshot table rebuilt from entries, kept as a cache, never as the truth.
- **Alternatives**: a `balance` column updated in place (simple, but exactly what the Scope rules out); single-entry "transactions with +/- amounts" (can't prove money wasn't created); an external ledger service like TigerBeetle or Formance (excellent, but another system to host and explain in 3 days).

## 2026-12-09 — The database enforces the ledger rules, not just the Python code
- **Decision**: PostgreSQL itself refuses (1) any UPDATE or DELETE on transactions and entries (trigger, same function as the audit log); (2) any transaction whose debits ≠ credits, or with fewer than two entries, checked at COMMIT by a deferred constraint trigger; (3) zero or negative amounts (CHECK); (4) an entry whose currency differs from its account's (composite foreign key on `(account_id, currency)`); (5) a second transaction with the same reference (UNIQUE); (6) reversing a transaction twice (UNIQUE `reverses_transaction_id`).
- **Why**: "defence in depth". The ledger service already checks all of this, but a future bug, a script, or someone with database access could bypass the service. The tests write raw SQL on purpose to prove each guard works.
- **Note**: a *deferred* trigger runs at commit, not per row, because entries are inserted one at a time and are only balanced once all are in.

## 2026-12-09 — Corrections are reversals, never edits
- **Decision**: `reverse_transaction()` posts the mirror image of a transaction (debits ↔ credits) as a new `reversal` transaction linked to the original. A transaction can be reversed once; a reversal can't be reversed (post a new movement instead). Reversals must pass the balance check too: you can't reverse a salary the user already allocated.
- **Why**: FR-27 ("reversals and refunds create corresponding entries rather than silently overwriting history"). Stage 7 uses this for failed transfers: the money returns to the salary account, and both the attempt and its reversal stay visible.

## 2026-12-09 — Concurrency: row locks in a fixed order + unique references
- **Decision**: before posting, the service locks every account involved with `SELECT ... FOR UPDATE`, always sorted by id, then reads balances, checks them and inserts. The reference is checked after locking (repeat → return the existing transaction), and the insert uses `ON CONFLICT DO NOTHING` as a second safety net. The caller commits, so a business record (e.g. a split run) and its postings are saved together or not at all.
- **Why**: without the lock, two requests could both read "₦10 available" and both spend ₦6. Sorting the locks means two postings on the same pair of accounts queue up instead of deadlocking (each waiting for the other forever). Proven by tests that fire 5 parallel requests: 5 × ₦3 allocations from ₦10 → exactly 3 succeed; 5 identical salary notifications → 1 receipt; 5 reversals → 1.
- **Alternatives**: SERIALIZABLE isolation (correct too, but failed transactions must be retried by the caller, harder to explain); optimistic version columns (needs a stored balance, which we don't have); an application-level mutex (doesn't work across processes).

## 2026-12-09 — Idempotency for money lives in the ledger reference
- **Decision**: every posting needs a `reference` that names the movement (e.g. `salary:<provider reference>`, later `split:<run id>:<rule id>`). The same reference with the same lines returns the existing transaction (`created=False`); the same reference with different lines is refused (`409 reference_conflict`).
- **Why**: FR-28's "no duplicate execution" becomes a database guarantee: a duplicate webhook or a retried job can't post twice. The client-facing `Idempotency-Key` header (for "Run Now") comes in stage 6, where the first client POST that moves money appears; stage 2 has no such endpoint.

## 2026-12-09 — Wallets: archive instead of delete; refuse while holding money
- **Decision**: `DELETE /v1/wallets/{id}` sets `deleted_at` on the wallet and `closed_at` on its ledger account; it never removes rows. It answers `409 wallet_not_empty` (with the balance) while the wallet holds money, and the refusal is audited. A closed account refuses new postings. The delete locks the wallet's ledger account first, so it can't race an allocation (tested: delete and allocate at the same instant, 10 rounds, never a deleted wallet with money in it). Deleting twice returns 204 both times.
- **Why**: FR-09 ("a Wallet with a non-zero balance or pending transactions cannot be silently deleted"), project rule "deleting never deletes history".
- **Open question for Nife**: with no FR-11 endpoint yet, a funded wallet can't be emptied, so it can't be deleted. Options in the stage 2 recap.

## 2026-12-09 — Wallet rules and limits
- **Decision**: names 1–60 characters, unique per user among active wallets, ignoring case (a partial unique index on `lower(name)`); categories exactly as FR-09; `target_amount_kobo` optional, a strict integer between 1 and 10,000,000,000,000 kobo (₦100 bn), so `1500.5`, `"1500"` and `true` are rejected; at most 20 active wallets per user (the user row is locked during create so the count stays exact); create is rate-limited (30/min per IP). Wallets are allowed before KYC (FR-06).
- **Why**: duplicate names would make split rules and history confusing; the limit and rate limit stop scripted abuse; strict integers keep floats out of money from the very first request.
- **Target progress**: `floor(balance × 100 / target)`, capped at 100, with `reached` and `remaining`. Integer maths only.

## 2026-12-09 — Other user's wallet → 404, not 403
- **Decision**: every wallet query filters by the caller's user id, so another user's wallet id answers `404 not_found`.
- **Why**: a 403 would confirm the id exists (a small information leak). OWASP calls this "broken object level authorization"; the test suite checks GET, PATCH, DELETE and activity for it.

## 2026-12-09 — Money in responses: integer kobo + currency + display string
- **Decision**: every amount is `{"amount_kobo": 150000, "currency": "NGN", "formatted": "₦1,500.00"}`. Clients compute with `amount_kobo` only; `formatted` is built with integer `divmod`, never floats.
- **Provider boundary**: Flutterwave's API takes and returns naira amounts, not kobo. Conversion happens only inside the Flutterwave adapter (stage 5/7), with integer checks (a naira amount with more than 2 decimals is rejected, never rounded). The ledger and engine only ever see kobo.
- **Lists**: `limit` (1–100, default 20) + `offset`, answer `{"data": [...], "pagination": {"limit", "offset", "total"}}`. Offset pagination is simple and fine for small lists; cursor pagination would be the upgrade for long transaction histories (stage 9 can revisit).

## 2026-12-09 — Admin ledger integrity check
- **Decision**: `GET /v1/admin/ledger/integrity` re-adds the whole ledger: every transaction balanced, total debits = total credits, no user account below zero, and provider cash = what PaySplit owes users. Audited. Stage 8's scheduler will run the same function and alert on a mismatch; stage 7 will compare `provider_cash` with the provider's real balance (reconciliation).
- **Why**: the brief asks that "amounts always reconcile". The database already prevents most problems; this proves it on demand, and a test shows it catches corruption written with the triggers switched off.

## 2026-12-09 — Profile: country from a supported list, phone validated with libphonenumber, stored as E.164
- **Decision**: `PUT /v1/me/profile` needs both fields (FR-03). The country must be one the region router has providers for (Nigeria today); others get `422 country_not_supported`. The phone is checked with the `phonenumbers` package (Python port of Google's libphonenumber): it must be a valid **mobile** number of that country, and is stored in E.164 (`+2348031234567`). The country is locked (`409 country_locked`) once verification has started; the phone can change any time. The audit log records which fields changed, never the number.
- **Why**: a regex can't know Nigerian number ranges; libphonenumber is what Android and most SMS providers use. E.164 is the one format SMS, payment and KYC providers all accept. Locking the country stops someone starting KYC under one country's rules and switching.
- **Alternatives**: free-text phone (can't validate per country, FR-03 requires it); accepting any country and failing later at KYC (PRD §13: launch only supported markets).

## 2026-12-09 — KYC: Didit hosted session, PaySplit never holds the BVN/NIN
- **Decision**: `POST /v1/kyc/sessions` calls `VerificationProvider.start_kyc` (Didit `POST /v3/session/` with our workflow id, our user UUID as `vendor_data`, optional `expected_details.identification_number_type` = BVN/NIN, and a callback URL). The user does the BVN/NIN lookup (NIMC/NIBSS) and liveness on Didit's page. We store the session id, its status and the identifier TYPE only.
- **Why**: FR-05 "sensitive identity information is masked and protected": the strongest version is not having it. Smaller breach impact, simpler logs, less compliance surface. The user's UUID links results back without sending Didit any personal data.
- **Resume**: calling start again returns the unfinished session (FR-04 "return without repeating completed steps"). Didit itself returns the same unfinished session for the same `vendor_data` (verified with real sandbox calls on Dec 9), so even two parallel starts create one session.
- **Attempts**: capped at 5 per user (`KYC_MAX_ATTEMPTS`) because each live Nigerian lookup costs $0.35; plus a rate limit (10/hour per IP).
- **Stage 5 consequence**: see "Salary account identity number: fetched from Didit, never stored" below.

## 2026-12-09 — KYC statuses: three layers, mapped in one place each
- **Decision**: (1) the Didit adapter maps Didit's exact words to a provider-neutral `KycSessionState` (open, needs_user_action, in_review, approved, rejected, closed, approval_expired); (2) each state gives the Scope's four-value status (pending / in_review / approved / rejected); (3) `services/kyc.py` maps the state to the PRD's seven user statuses. Table in `docs/kyc.md`.
- **Why**: the Scope's four values can't tell "still busy" (In progress) from "walked away, start again" (Action required), which FR-05 needs. Adding a state layer keeps the core provider-agnostic: a second provider only maps its words to the same states.
- **Unknown provider words** are ignored (never mapped to approved). The user's status is always the status of their newest verification, copied onto the user row for fast eligibility checks and changed only by the KYC service.

## 2026-12-09 — KYC webhooks: stored once, late events lose, decisions don't revert
- **Decision**: every verified webhook is inserted into `webhook_events` with `UNIQUE (provider, dedupe_key)` (Didit's `event_id`, constant across retries) using `INSERT ... ON CONFLICT DO NOTHING` before anything else; a duplicate answers `200 duplicate`. Then the verification row is locked (user row first, then verification, always in that order) and `apply_result` decides: older than the last applied provider timestamp → `ignored_stale`; same second but less advanced → `ignored_stale`; a progress status after Approved/Declined → `ignored_final`; a newer decision (manual review override) or Kyc Expired → applied and audited. Events for unknown sessions, other webhook types or a mismatched `vendor_data` are recorded and answered 200 (a non-2xx would only make Didit retry). Only ids and statuses are stored, never the payload (it holds names and dates of birth).
- **Why**: Didit sends status and data events in parallel and retries failures (5 s timeout, 2 retries), so arrival order is not change order. The project rule says statuses never move backwards after they're final; a reviewer's later decision is the authoritative result (FR-05), so it is allowed but audited.
- **Timestamps**: we only compare the provider's timestamps with each other, never with our clock. A polled result (refresh) has no provider timestamp, so it relies on the finality rule alone.
- **Missed webhooks**: `POST /v1/kyc/refresh` asks `GET /v3/session/{id}/decision/` and goes through the same `apply_result`. Stage 8's scheduler will call the same function for sessions stuck in progress.
- **Proven by**: tests for sequential and concurrent duplicates (5 at once → 1 applied), late and same-second events, decision finality, reviewer override, approval expiry, forged/replayed signatures (nothing recorded); and a live run on the local app (In Review → late In Progress ignored → Approved → duplicate → late In Progress ignored → forged 401).

## 2026-12-09 — Eligibility: one server-side check for every money action
- **Decision**: `services/eligibility.py` lists the FR-06 restricted actions (activate rules, run splits, receive salary / get a salary account, beneficiary transfers, wallet → salary). Money endpoints in stages 4–7 use `Depends(require_eligible(action))`, which answers `403` with `email_not_verified`, `profile_incomplete` or `kyc_required`, plus the action, the KYC status and the next step. `GET /v1/me/eligibility` shows the same list so a client can explain what's locked (FR-02). Configuration endpoints (wallets, beneficiaries, draft rules) don't call it.
- **Why**: FR-06 "every restricted action is checked by the backend; a user cannot bypass restrictions by sending a direct API request". One function means one place to audit; a test mounts a protected route and calls it directly to prove the bypass fails.

## 2026-12-09 — Tiered limits: two tiers (approved by Nife, Dec 9)
- **Decision**: two separate tiers, in `services/limits.py`:

  | Tier | Who | Each beneficiary transfer | Beneficiary transfers per Lagos day | One salary pay-in |
  |---|---|---|---|---|
  | `tier_0_unverified` | KYC not approved (any status other than `approved`, including pending review) | ₦0 | ₦0 | ₦0 |
  | `tier_1_verified` | KYC approved (BVN or NIN + liveness) | ₦1,000,000 | ₦5,000,000 | ₦20,000,000 |

- **Unverified = no money movement at all** (PRD FR-06: no transfers before KYC approval). It is enforced twice: first by the eligibility check (`403 kyc_required` on every money action), and the tier-0 limits of ₦0 are a second, independent guard (`check_transfer` refuses even 1 kobo; `payin_within_limit` is false). Tests: `tests/test_eligibility_limits.py`.
- Above the pay-in limit, stage 5 holds the pay-in for review instead of splitting it. Wallet allocations are internal ledger moves and have no limit. KYC approval never bypasses limits (FR-06).
- **Why these numbers**: a salary-routing product must handle real Nigerian salaries; the daily ₦5m matches the transaction ceiling of CBN's top KYC tier, and the per-transfer cap limits damage from a compromised account.
- **Honest caveat (for the writeup)**: under CBN's three-tier KYC rules, BVN **or** NIN alone is Tier 1 (about ₦50,000 per transaction and a ₦300,000 maximum balance); Tier 2 needs BVN **and** NIN plus an ID document, and Tier 3 adds address verification. Real launch limits would follow those tiers (PRD §14 lists limits as an open compliance decision). For this assessment the amounts keep the demo usable and are easy to change in one file.
- **Alternatives**: no limits for verified users (the brief expects tiers); CBN Tier 1 numbers (a typical salary couldn't be split).

## 2026-12-09 — Salary account identity number: fetched from Didit, never stored (approved by Nife, for stage 5)
- **Decision**: when stage 5 creates the Flutterwave static virtual account, it fetches the identity number the user verified from Didit's decision API (`GET /v3/session/{id}/decision/`), passes it straight to Flutterwave in memory, and never stores or logs it (not in the database, audit log, logs or error messages). If the user verified with **NIN**, we send `nin`; with **BVN**, `bvn`. If Didit can't give us a number (or Flutterwave refuses it), the API answers a clear error asking the user to re-verify with BVN (e.g. `409 reverify_with_bvn`).
- **What Flutterwave accepts (checked Dec 9 with real test-mode calls)**: `POST /v3/virtual-account-numbers` with `is_permanent: true` and only `nin` → `200 "Virtual account created"` (Mock Bank); only `bvn` → `200`; neither → `400 "BVN or NIN is required for static account number"`. Flutterwave's docs say the same ("you need your customer's NIN or BVN"). So NIN users don't need to re-verify; the BVN error path is kept for the cases above.
- **To check in stage 5**: exactly where Didit's decision puts the number and its type for a Nigerian lookup (the docs show `id_verifications[].id_lookup.comparison` rows with `field: identification_number`, but not the Nigerian type label). Didit's sandbox doesn't run real NIMC/NIBSS lookups, so a simulated session may have no number: stage 5 must say so openly and use Flutterwave's documented test value only in test mode, never silently.
- **Why**: keeps the "we never hold BVN/NIN" guarantee from stage 3 while still meeting Flutterwave's requirement.

## 2026-12-09 — Didit workflow: Nigeria is lookup-only (checked through the API)
- **Checked** with `GET /v3/workflows/{uuid}/` (published version 1): `methods.NGA.id_lookup.enabled = true` (source `nga_national_id`), `methods.NGA.document.enabled = false`, `methods.NGA.wallet.enabled = false`, and every Nigerian document type (passport, driver's licence, ID card, residence permit) has `enabled = 0`. Liveness is on (`face_liveness_method = PASSIVE`, `skip_liveness_and_face_match = false`). Minimum age 18.
- **Left to review (Nife)**: the lookup's outcomes `on_no_match`, `on_partial_match` and `on_provider_error` are all `fallback_to_document`, and `enable_id_verification_fallback = true`. With documents switched off it's unclear what the user then sees; setting them to decline (no match) and review (partial match / provider error) would make the flow strictly lookup-only. Also confirm on the sandbox hosted page that **both BVN and NIN** are offered (the source is named `nga_national_id`).

## 2026-12-09 — Outgoing request URLs are not logged
- **Decision**: the `httpx`/`httpcore` loggers are set to WARNING.
- **Why**: at INFO, httpx logs every request URL as plain text, which bypasses our field-based redaction. Found during the stage 3 live run (Didit session ids appeared in the log); the same would have logged account numbers from the Paystack lookup query string in stage 4.

## 2026-12-09 — A failed BVN/NIN lookup is "Action required", not "Rejected" (Nife's decision)
- **Context**: in Didit's Simple workflow with document capture off, every lookup outcome other than a match (no match, partial match, provider error) is locked to "Declined"; it can't be routed to manual review. Nife set "no match" to decline and kept it that way.
- **Decision**: the Didit adapter reads the decision's per-step results when the status is "Declined": a failed liveness check → `rejected` (`liveness_failed`); a failed face match → `rejected` (`face_mismatch`); a lookup `no_match` / `format_rejected` → new state `lookup_failed` with `id_not_found` (or `details_mismatch` when the number itself matched); `partial_match` → `details_mismatch`; `provider_error` → `provider_unavailable`. `lookup_failed` maps to the user status **Action required** with a clear message per reason (`GET /v1/kyc` → `reason_message`), and the user retries with a new session. A provider outage doesn't use up one of the 5 attempts. Anything declined without such detail stays `rejected` (`other`). The Scope's normalized status for `lookup_failed` is still `rejected` (the provider did decline); only the user-facing status differs.
- **Pending review** handling stays (if Didit ever sends "In Review", the user sees Pending review), but nothing depends on it.
- **Privacy**: only `status`, `outcome` and `result` fields are read. The lookup's comparison rows also hold the number the user typed; it is never copied, stored or logged (tested with a fake BVN in the payload).
- **What we could and couldn't verify**: Didit's sandbox `simulate` endpoint sets the status but leaves the per-step results empty (checked Dec 9 with the `lookup_no_match`, `lookup_partial_match`, `lookup_provider_error` and `decline_liveness_attack` scenarios), so a simulated decline is classified as `rejected` / `other`. The classification is built and tested against Didit's documented decision format. To see it with real per-step data in sandbox: open a session's hosted page, pick a lookup scenario in Didit's sandbox picker, and complete the flow.
- **Alternatives**: treating every Declined as Rejected (a typo in a NIN would look like fraud); treating every Declined as Action required (a failed liveness check would look like a typo).

## 2026-12-09 — Account-name lookup: Flutterwave first, Paystack fallback, cached once per account (Nife's design, stage 4)
- **Decision**: `get_account_name_resolver()` now returns a `FallbackAccountNameResolver` chain: `ACCOUNT_LOOKUP_PROVIDER` (default `flutterwave`) then `ACCOUNT_LOOKUP_FALLBACK` (default `paystack`, or `none`). Successful answers are stored in a new table `resolved_account_names` (unique per bank code + account number), and every lookup checks it first, so each account reaches a provider **once**, whichever user adds it. If no provider can answer, the beneficiary is saved with `name_status = unverified` instead of failing; `POST /v1/beneficiaries/{id}/verify-name` retries.
- **How answers combine**: first name wins; "not found" from Flutterwave still lets Paystack answer (Flutterwave test mode only knows its own test accounts); "not found" with no name from anyone → `422 account_not_found` (FR-12: invalid details block creation); everyone unavailable → unverified. Outages are never cached.
- **Update Dec 10 (bug fix)**: only the PRIMARY's "not found" is final. Before, Flutterwave unavailable + Paystack "not found" answered `422 account_not_found`, which blocked the user, against the rule above. Paystack's test mode answers "not found" for most real accounts (it didn't even know `044/0690000031` on Dec 10), so its "not found" can't prove a number is wrong. Now: Flutterwave "not found" (and no fallback name) → 422; Flutterwave unavailable and Paystack "not found" or unavailable → saved as `name unverified`, retry with `verify-name`. *Alternative*: trust any provider's "not found" (blocks real users during a Flutterwave outage).
- **Why**: Flutterwave pays out, so its own lookup is the best check, and it recovered on Dec 9 (`044/0690000031` → "Forrest Green", confirmed again through the running API at ~3:30 PM Lagos). Paystack covers Flutterwave outages (one lasted ~8 hours on Dec 9). Caching respects Paystack's 3-a-day test limit and live lookup fees. Saving as unverified keeps the user moving during an outage, while the activation check keeps money safe.
- **Safety rules around it**: a rule paying an unverified beneficiary can't be activated; lookups are rate-limited per IP (20/min) and per user (30/hour) because name lookup can be abused to harvest names; account numbers are masked (`******0031`) in every response and never logged or written to the audit log.
- **Alternatives**: block saving when lookup fails (rejected by Nife: an outage shouldn't stop onboarding); cache "not found" too (rejected: an outage could be mistaken for a bad number); a cache expiry (not needed for the assessment; a renamed account would be caught by the bank at transfer time).

## 2026-12-09 — Bank list from the payment provider, cached, with a built-in fallback
- **Decision**: `GET /v1/banks` serves Flutterwave's `GET /v3/banks/NG` list (de-duplicated by code), cached in memory for 6 hours. If Flutterwave is down and nothing is cached, a built-in list of 18 major Nigerian banks (standard CBN codes) is returned with `source: "fallback"`. Beneficiary bank codes must be on the list (`422 bank_not_supported`); the bank name is taken from the list, not typed by the user.
- **Why**: only banks the payout provider can pay are useful; caching avoids a provider call on every form load. The Nigeria payment provider in the region router is now Flutterwave (Paystack stays for its webhook probe and as lookup fallback).

## 2026-12-09 — Beneficiary safety rules
- **Decisions**: one user can't save the same bank account twice (partial unique index), so "one rule per beneficiary" can't be dodged with a duplicate; changing the bank or account number re-runs the name lookup and is **refused while an active rule pays that beneficiary** (`409 rule_active`: pause first); deleting is an archive and is refused while any rule points at it (`409 destination_has_rule`). The same delete guard was added to wallets.
- **Why**: a stolen session should not be able to silently redirect someone's salary; history must keep pointing at real rows (FR-12, FR-17).
- **Alternatives**: automatically pause or delete the rule (silent side effects on money settings); allow it and only audit (too easy to abuse).

## 2026-12-09 — Split rules: integers, database-enforced uniqueness, explicit activation
- **Decisions**: fixed amounts in kobo, percentages in **basis points** (1 bp = 0.01%, 2500 = 25%), both integers, so no floats appear even in percentages. One rule per wallet/beneficiary is enforced by partial unique indexes (concurrent creates: exactly one wins, tested). Status `draft → active → paused`, delete = archive. Activation needs KYC (`require_eligible(ACTIVATE_SPLIT_RULE)` plus the same check inside the service) and an explicit `{"confirm": true}` (FR-16). Pausing never needs KYC: stopping money is always allowed. The destination can't change after creation (delete and recreate). Every rule reports `operational` and `blockers` (FR-17).
- **Our own extra guard**: active percentage rules may not exceed 100% in total (`409 percentage_total_exceeded`), checked under a per-user row lock so two simultaneous activations can't both pass (tested). Drafts may exceed it. Fixed rules can't be checked in advance (salary unknown); the engine skips what can't be fully funded (FR-19, stage 6).
- **Alternatives**: decimal percentages (floats or Decimal strings: harder to keep exact); auto-activating on create (FR-16 requires review + confirmation); allowing destination changes (would break "one rule per destination" history).

## 2026-12-09 — Expected salary date: a day number, computed in Lagos time, display only
- **Decision**: `users.expected_salary_day` (1–31, database check). `GET/PUT /v1/me/salary-date` returns the next date it falls on in Africa/Lagos time, using the month's last day when the month is shorter (31 → Feb 28/29). The "next expected split date" is the same day, with a note that splits run only after a confirmed salary. Nothing reads this date to start a split.
- **Why**: FR-08 says the date is an estimate and must never trigger a split. "Salary still awaited" on the dashboard needs pay-in data and comes with stage 9.

## 2026-12-09 — Salary account: Flutterwave static virtual account, identity number read from Didit at creation (stage 5)
- **Decision**: `POST /v1/salary-account` (KYC approved only) creates a Flutterwave **static** (permanent) virtual account. The BVN or NIN is read from the user's latest approved Didit decision (`GET /v3/session/{id}/decision/`, the lookup step's `source_data`) at that moment, passed straight to Flutterwave (`nin` for NIN users, `bvn` for BVN users) and then dropped. It is never stored, logged or audited; we keep only which *type* was used. If Didit's decision has no number, the answer is `409 reverify_with_bvn` (Nife's rule, Dec 9).
- **Idempotency**: one salary account per user (unique `user_id`); the row is claimed under a user row lock before the provider call, so two parallel requests can't create two accounts. Flutterwave does **not** reject a repeated `tx_ref` (checked Dec 9: it creates a second account), so the reference is `psva_<user>_<attempt>` and a new attempt is only allowed after a failure or a 2-minute stale pending.
- **Alternatives**: storing the BVN at KYC time (rejected: PaySplit never holds identity numbers); asking the user to type it again (worse UX and the number would no longer be the verified one); dynamic (temporary) accounts (an employer needs one fixed account number).

## 2026-12-09 — Sandbox-only test NIN when Didit's sandbox gives no number
- **Problem**: sessions approved through Didit's sandbox `simulate` endpoint carry no lookup data (`database_validations` is null; confirmed live Dec 9), so the strict rule blocks every demo user with `reverify_with_bvn`.
- **Decision**: an optional `SANDBOX_TEST_NIN` setting (a made-up 11-digit number, never a real person's). It is used **only** when Didit has no number **and** the Flutterwave key is a test key (`FLWSECK_TEST…`). The account is flagged `identity_source = sandbox_test_number` and the API shows `sandbox_identity: true`, and a warning is logged (without the number). With a live key the setting is ignored and the strict rule applies.
- **Alternatives**: strict only (no demo possible without a real person completing Didit's hosted page); a real Didit run with a real NIN (fine in production; never with real numbers in tests).

## 2026-12-09 — A pay-in is credited only after Flutterwave's verify API confirms it
- **Decision**: a webhook is only a *hint*. After checking the `verif-hash` header (constant-time compare with `FLUTTERWAVE_SECRET_HASH`), we call `GET /v3/transactions/{id}/verify` and use the status, amount and currency **Flutterwave reports**, never the webhook body (tested: a webhook that lies about the amount changes nothing). If verify can't be reached we answer 503 so Flutterwave retries.
- **Exactly once**: three layers stop a double credit: a PostgreSQL advisory lock on the provider transaction id (two webhook copies and an admin "check" queue up instead of racing), a unique index on `(provider, provider_transaction_id)`, and the unique ledger reference `salary:flutterwave:<id>`. Webhook events are also stored once per event id. Tested with duplicates, concurrent deliveries and retries.
- **Matching**: by our own reference (`tx_ref`): `psva_…` = the user's salary account, `psadm_…` = an admin pay-in. Unknown references are recorded as `unmatched` and never credited.
- **Alternatives**: trust the webhook body (a leaked hash would let anyone mint money); poll only (slower, and Flutterwave's webhook is the normal path).

## 2026-12-09 — Provider fees get their own ledger account
- **Decision**: a new system account `provider_fees`. A ₦250,000.50 pay-in with a ₦3,500.01 Flutterwave fee posts: provider cash +₦246,500.49, provider fees +₦3,500.01, user salary +₦250,000.50. The user is credited the full salary (fees are PaySplit's cost), and the integrity check now requires *owed to users = cash + fees*.
- **Why**: Flutterwave settles the amount minus its fee, so without this account cash would never reconcile with what users are owed. Splits use the full salary the employer sent (FR-19 "original confirmed salary").
- **Alternatives**: deduct the fee from the user (would make percentage rules unpredictable and isn't how a salary account works); ignore fees (the books would be off by every fee).

## 2026-12-09 — Admin pay-in uses a real Flutterwave test charge (FR-32)
- **Decision**: `POST /v1/admin/salary-payins` (Idempotency-Key header required) creates a Flutterwave `bank_transfer` charge in test mode with reference `psadm_…`. Flutterwave completes it on its own (~20–30 s) and sends `charge.completed`; the same webhook → verify → credit path as a real salary runs. `POST /v1/admin/salary-payins/{id}/check` asks Flutterwave directly (useful when the webhook can't reach the server, e.g. locally). Only verified users with an active salary account, within the ₦20m pay-in limit, can receive one.
- **Idempotency-Key**: the key is stored with a fingerprint of the request; the same key + same body replays the first answer, the same key + a different body is `409 idempotency_key_reused`.
- **Isolation (FR-32)**: admin pay-ins are stored with `source = admin_payin`, the admin's id, and only work with a test key, so they are never shown as a live customer salary.
- **Alternatives**: crediting the ledger directly from the admin endpoint (would skip the provider event flow FR-32 requires).

## 2026-12-09 — Over-limit or no-longer-verified pay-ins are credited but held from splitting
- **Decision**: if money arrives for a user whose KYC is no longer approved, or above the ₦20m pay-in limit, it is still credited (it has really arrived and is theirs) but marked `split_eligible = false` with a `hold_reason`, so the stage 6 engine won't split it automatically.
- **Alternatives**: refusing or bouncing the money (it's already at the provider; refunding is a manual process).

## 2026-12-09 — Blank environment variables mean "not set"
- **Decision**: optional settings that are set to an empty string (common in Render and `.env` files) are treated as not set.
- **Why**: an empty `FLUTTERWAVE_SECRET_HASH` must mean "webhooks not configured" (refused), never "the hash is the empty string".

## 2026-12-09 — Split engine: one transaction per run, a pure calculator, and database-enforced "once" (stage 6)
- **Decision**: the calculation (`app/services/split_planner.py`) is a pure function: rules + amounts in, decisions out, no database or clock. The engine (`app/services/splits.py`) gathers inputs under a lock on the user's row, calls it, and records the result (execution + every allocation + every ledger posting) in **one database transaction**. Run Now's preview calls the same function.
- **FR-19 as implemented**: rules in priority order, ties to the earlier-created rule; percentages are of the **original confirmed salary**, rounded **down** to the kobo (integer `//`); every rule (fixed or percentage) must fit in what is left, otherwise it is **skipped in full** with its requested and available amounts; evaluation continues; the rest stays in the salary account. Status: Pending if any allocation awaits confirmation, Successful if all succeeded, Partially Completed if some did, Failed if none did. A random test runs 500 rule sets and checks allocations never exceed available funds and are never partial.
- **"Once" guarantees**: `UNIQUE (salary_payment_id)` on `split_executions` (one automatic split per salary payment), `UNIQUE (user_id, idempotency_key)` for Run Now, a unique ledger reference per allocation (`split:<execution>:<rule>`), and the user-row lock so two runs for one user queue up. Tested with five concurrent webhook copies and two simultaneous Run Now clicks.
- **When it runs**: right after a pay-in is credited, in its **own** transaction, so a split problem can never undo a credit. If a split is interrupted, the next copy of the webhook (Flutterwave retries) or the next admin check finishes it (tested with a simulated crash: nothing half-moved). The stage 8 scheduler will also sweep `payments_awaiting_split()`.
- **Alternatives**: computing and posting rule by rule in separate transactions (a crash could leave half a split); calculating inside the database (harder to read and test); trusting code alone for "once" (a race could slip through).

## 2026-12-09 — Beneficiary allocations are set aside now and paid in stage 7
- **Decision**: a beneficiary allocation moves the money from the user's salary balance to `payouts_in_transit` in the ledger at split time and is `pending` with a unique `payout_reference` (`psout_…`). Stage 7 sends the transfer; on success the allocation becomes `successful`, on failure the money is reversed back to the salary account and the allocation becomes `failed`. Beneficiary allocations also respect the tier transfer limits (₦1m each, ₦5m per Lagos day): an allocation over the limit is skipped with `transfer_limit`.
- **Why**: later rules must see the money as gone (no double allocation), and FR-18/19 say pending allocations are not counted as successful, so the run shows **Pending** until the payout is confirmed.

## 2026-12-09 — Which funds Run Now may use
- **Decision**: Run Now uses the salary balance **minus** money earmarked elsewhere: confirmed payments still waiting for their own automatic split, and payments held because they were over the pay-in limit. Percentages in Run Now apply to the funds being split (there is no single salary payment behind it). Money held only because the user wasn't verified at arrival becomes usable by Run Now once they are verified (Run Now requires KYC).
- **Preview first (FR-18)**: `POST /v1/splits/run-now/preview` returns the plan and a `preview_token` (a fingerprint of the plan). `POST /v1/splits/run-now` needs that token, `confirm: true` and an `Idempotency-Key`. If rules or funds changed in between, the answer is `409 preview_outdated` with the new token, so the user always gets what they reviewed.
- **Known edge**: money moved back from a wallet (FR-11) is unallocated salary again, so a later Run Now may allocate it. That's the user's choice and matches "funds currently available".
- **Alternatives**: storing previews in a table (more state for the same guarantee); letting Run Now use all of the balance (it could take money a salary payment's own split needs).

## 2026-12-09 — FR-11 Move to Salary Account: an internal ledger move, built
- **Decision**: built as `POST /v1/wallets/{id}/move-to-salary` (with a `/preview`): a ledger transaction from the wallet to the user's salary account, fee ₦0.00, KYC required, `Idempotency-Key` required (the ledger reference is built from it, so a retry can't move money twice and the same key with a different amount is `409 reference_conflict`). No provider call is needed, because wallets and the salary account are both PaySplit ledger balances at the same provider (FR-11's "subject to provider support" is satisfied). Overdrawing is impossible (ledger balance check under row locks; tested with two concurrent moves).

## 2026-12-09 — No Paystack webhook route
- **Decision**: `/webhooks/paystack` was removed (it now answers 404) and the deploy guide no longer asks for a Paystack webhook URL. The Paystack adapter keeps its signature check (still unit-tested) in case it is ever used again.
- **Why**: Paystack is only the fallback for account-name lookup; nothing it could send is acted on. An unused public endpoint is attack surface with no benefit.

## 2026-12-09 — Flutterwave transfers go through the Fixie proxy, and only transfers (stage 7, Nife's decision)
- **Decision**: Flutterwave transfer-create (`POST /transfers`) and transfer-status (`GET /transfers?reference=`) calls go through the **Fixie** static-IP proxy, read from `FIXIE_URL`. Every other Flutterwave call (banks, name lookup, virtual accounts, pay-ins, pay-in verify) goes direct. If `FIXIE_URL` is missing, the adapter raises `TransferNotSent("proxy_not_configured")` **without any network call**; it never falls back to going direct.
- **Why**: Flutterwave only accepts transfer calls from whitelisted IPs (stage 0: `400 Please enable IP Whitelisting`), and Render's free plan has no fixed outbound IP (only shared /24 ranges, which Flutterwave's whitelist doesn't take as ranges, and which other Render customers share). Fixie gives two fixed IPs to whitelist.
- **Free-plan limit**: Fixie's free plan allows **500 requests a month** (Fixie answers `407` once it is used up and emails at 75%). Routing only transfer calls keeps us far below it: a payout normally costs 2 requests (send + webhook confirmation), plus sparse status checks (2, 5, 15, 60 minutes, then every 6 hours) only if no webhook arrives. Duplicate webhooks are answered from our records without a proxy request.
- **Security**: `FIXIE_URL` contains a password. It is a `SecretStr` (never printed in settings), never logged, error messages carry only the httpx error class (the original exception is dropped with `from None`), and the log redactor removes `user:password@` from any URL in any log value. TLS runs end to end through the proxy's CONNECT tunnel, so Fixie can't read our Flutterwave key. The admin setup check (`GET /v1/admin/payouts/setup`) says whether it is configured, never what it is. `trust_env=False` on the transfer client so machine-wide proxy variables can't change the route.
- **Alternatives**: QuotaGuard (rejected by Nife: paid after a 3-day trial, which breaks the brief's free-tools rule); whitelisting Render's outbound ranges (not fixed, shared, not accepted as ranges); sending transfers from Nife's laptop (not a deployed system); mocking transfers (not allowed: the brief requires real sandbox integrations).

## 2026-12-09 — Payout state machine: write first, check before retrying, one reference while unsure (stage 7)
- **Decision**: one `payouts` row per beneficiary allocation (UNIQUE `split_allocation_id`), created in the split's own transaction, and one `payout_attempts` row per provider call (`send` or `status_check`), each with its outcome (FR-28). Statuses: `pending`, `retrying`, `success`, `failed` (Scope Appendix B); success and failed are final.
- **Rules**: (1) a send is committed as `in_flight` **before** the HTTP call, so a crash mid-call is seen by the next run, which checks the status instead of resending; (2) a timeout or unclear answer is `uncertain` and is followed by a **status check**, never a resend (FR-18 "provider timeouts are reconciled before potentially duplicate retries"); (3) "Flutterwave has no record" only counts 5 minutes after the send, and is followed by a resend with the **same** reference (Flutterwave refuses a reference it already has, so a beneficiary can't be paid twice even if our view was wrong); a **new** reference (`_r2`, `_r3`) is used only after Flutterwave confirmed the previous one failed, or we certainly never reached it; (4) at most **3 sends**, 1 then 3 minutes apart (short so a sandbox demo finishes in minutes); (5) before every send the user must still be verified and the beneficiary must still exist.
- **Money**: success posts `payouts_in_transit -> provider_cash` (new `ledger.settle_payout`); final failure posts a **reversal** of the set-aside entry (FR-27), the allocation becomes `failed` with amount 0 and the split's beneficiary total goes down by the same amount; the split status is recomputed with `split_planner.overall_status` under a lock on the execution row (two transfers of one split finishing together can't leave a stale status).
- **Concurrency**: the worker claims due payouts with `SELECT ... FOR UPDATE SKIP LOCKED` and a 2-minute lease (tested: five workers at once send one transfer).
- **A missing proxy counts as a failed attempt**: after 3 attempts the money returns to the salary account with `proxy_not_configured` shown on the payout, rather than sitting in transit indefinitely. *Alternative*: keep it pending until the proxy appears (money stuck, status misleading).
- **Alternatives**: retry with a new reference after a timeout (could pay twice); never retry automatically (FR-28 asks for recorded retries); store attempts as JSON on the payout (harder to query and constrain).

## 2026-12-09 — Transfer webhooks are hints; contradictions are flagged, not applied (stage 7)
- **Decision**: `transfer.completed` is matched to a payout by our reference (the test-mode mock suffix is stripped by the adapter), deduplicated in `webhook_events`, then **re-checked with Flutterwave** before anything changes, as for pay-ins. If Flutterwave can't be asked (outage, proxy missing) we answer `503` so it sends the event again. Unknown references get `200 ignored_unknown_transfer`.
- **Final means final**: a late `pending` after `success` changes nothing; an answer that contradicts a final status (e.g. `SUCCESSFUL` for a payout we reversed) is **not applied**: the payout gets `needs_review_reason`, an error log and an audit row, and shows in `GET /v1/admin/payouts?needs_review=true` (Scope: "mismatches are detected and surfaced"). Fixing money by hand is an admin decision, not something a webhook may trigger.

## 2026-12-09 — Transfer fees are PaySplit's expense; bank details are copied into the payout (stage 7)
- **Decision**: the transfer fee Flutterwave reports (e.g. ₦10.75) is debited to `provider_fees` and credited from `provider_cash` in the settlement, like the pay-in fee: the user's allocation arrives in full. If the books ever show less cash at the provider than a confirmed transfer needs, the payout is flagged `needs_review` instead of being forced through.
- **Decision**: the payout copies bank code, account number and verified holder name at split time. Flutterwave pays bank + account number directly, so the old `create_recipient` method was removed from the `PaymentProvider` port (Paystack transfers stay blocked for starter businesses).
- **Sandbox outcome switch**: `FLUTTERWAVE_TEST_TRANSFER_MOCK` (`success` / `failure` / `none`, test keys only) picks Flutterwave's mock suffix (`_PMCKDU_1`, `_PMCK_ST_FDU_1`), so the demo can show both a success and a failure with retries.

## 2026-12-09 — When the payout worker runs (until the stage 8 scheduler)
- **Decision**: after every split commits (Run Now, salary pay-in webhook, admin pay-in check) a FastAPI background task runs the worker with its own database session, so transfers go out within seconds. Retries and status checks that fall due later run on `POST /v1/admin/payouts/run-due`, on the next split, and from stage 8 on the scheduler. Admin endpoints can't create a second transfer: they only run the same state machine. There is no "send a transfer" endpoint.

## 2026-12-09 — Payouts can go through Flutterwave v3 or the v4 developer sandbox (one setting)
- **Problem**: the v3 test account answers `HTTP 400 {"status": "error", "message": "merchant is not enabled to make transfers."}` to `POST /v3/transfers` (seen from Nife's laptop with whitelisting fixed, and again from a cloud thread on Dec 9). Virtual accounts, pay-ins, lookups and beneficiaries all work. Nife asked Flutterwave support to enable test transfers.
- **Decision**: keep v3 for everything, and add a second payout route through Flutterwave's **v4 developer sandbox**, chosen by `FLUTTERWAVE_PAYOUT_API` (`v3` default, or `v4`). Only transfers and transfer status change route; salary accounts, pay-ins and lookups stay on v3. The v4 code lives in its own adapter module (`app/providers/flutterwave_v4.py`) behind the same `PaymentProvider` port and the same provider name, so the split engine, ledger, payout worker and scheduler did not change.
- **v4 differences handled in the adapter**: OAuth client-credentials token (cached until a minute before it expires; the login call goes direct); `X-Scenario-Key` picks the sandbox outcome (`scenario:successful`, `scenario:insufficient_balance`, or none = stays pending), sent only to the sandbox host; references may only hold letters, digits and hyphens, so `_` becomes `-` on the wire and back; `X-Idempotency-Key` is derived from our reference, so a resend of the same reference returns the first transfer instead of creating a second; v4 has no "find by reference", so the status check reads recent transfer pages and matches exactly, and if it can't read to the end it answers "unknown" (never "not found", which would allow a resend); webhooks are verified with base64 HMAC-SHA256 of the raw body (`flutterwave-signature`) using `FLUTTERWAVE_V4_SECRET_HASH`.
- **Proxy**: v4 transfer and status calls keep Nife's stage 7 rule (through Fixie, refused without `FIXIE_URL`) by default. Whether the v4 sandbox whitelists IPs is unknown until the first call; `FLUTTERWAVE_V4_USE_PROXY=false` sends them direct if it doesn't (saves Fixie's 500 requests/month).
- **Is it a mock?** No: scenario keys are Flutterwave's own sandbox feature. The call reaches Flutterwave, is validated, gets a transfer id and a webhook. Only the receiving bank is simulated, as in any payments sandbox (v3's `_PMCK` suffixes work the same way).
- **Not yet verified against the real v4 API** (the v4 signup page didn't load on Dec 9; the cloud thread also can't reach the v4 hosts). Field names were taken from Flutterwave's v4 docs; `python scripts/sandbox_check.py flutterwave_v4` prints the real answer shapes on first use so the adapter can be adjusted. Amount units are assumed to be naira (the docs' examples use `50000` and `3000.44`, and the error "Amount must be at least 100NGN").
- **Fallback if neither route works by the Dec 10 freeze** (Nife's decision): document payouts as recorded but pending, quoting the exact Flutterwave error, in the README and writeup.
- **Alternatives**: Paystack transfers (blocked for starter businesses, stage 0); a fake provider that pretends to pay (not allowed: the brief requires real sandbox integrations); moving pay-ins to v4 too (more change late in the project for no gain).

## 2026-12-09 — The sandbox check can no longer pass by accident
- **Problem**: `flutterwave.transfer_duplicate_reference` passed when the repeat failed for **any** reason, including "merchant is not enabled to make transfers". Paystack's version always passed.
- **Decision**: both now pass only when the first transfer was accepted AND the repeat was refused with a duplicate-reference message; otherwise they fail and say why (e.g. "can't test: the first transfer wasn't accepted"). `scripts/sandbox_check.py` also loads `.env` itself (python-dotenv, `override=False`: shell variables win). Both are unit-tested (`tests/test_sandbox_check.py`).

## 2026-12-09 — Scheduler: GitHub Actions calls a protected tick endpoint (stage 8)
- **Decision**: background jobs run when `POST /v1/internal/scheduler/tick` is called with the `X-Scheduler-Token` header (constant-time compare with `SCHEDULER_TOKEN`; 503 if the server has no token, so it is never open). The existing keep-alive workflow (every 10 minutes) calls it after pinging `/health`. Admins can run it too (`POST /v1/admin/scheduler/run`, audited).
- **Why**: Render free has no cron and sleeps after 15 idle minutes, so an in-process timer can't wake itself. An outside call both wakes the app and runs the jobs. GitHub Actions is free for public repos and was already running.
- **Alternatives**: APScheduler in the app (stops when Render sleeps; double runs with two instances), Render cron (paid), cron-job.org (extra account and secret holder; kept as a fallback if GitHub's schedule is too late).

## 2026-12-09 — Scheduler: "what is due as of now", once per period, with a lease (stage 8)
- **Decision**: no job depends on an exact time. Tick jobs (missed splits, pay-in and payout reconciliation) sweep everything due; daily jobs run on the first tick after 8 AM Lagos; the monthly summary runs on the first tick on/after the 1st for the month before. A missed tick or a sleeping server is caught up by the next one.
- **No duplicates**: `scheduler_runs` has UNIQUE (job, period_key) (Lagos date / month / 5-minute window); a `running` row is a 10-minute lease (a crashed runner is taken over, attempts + 1); failed daily/monthly jobs retry up to 5 times. Underneath, the work stays idempotent on its own (UNIQUE split per payment, payout state machine, UNIQUE notification per event), which is what actually protects money.
- **Lease instead of Postgres advisory locks**: Neon's pooled connections (PgBouncer, transaction mode) don't keep session-level advisory locks reliably; a row with an expiry works everywhere and is visible to admins.
- **Pay cycle**: a pay cycle is one confirmed salary payment. "No duplicate runs for the same cycle" is the stage 6 UNIQUE `salary_payment_id`; the scheduler's job is to make sure no confirmed payment is left without its split. The expected salary date still never triggers a split (FR-08); it only drives reminders.

## 2026-12-09 — Reminders and monthly summary (stage 8)
- **Reminders**: one in-app notification per expected salary date (dedupe key `upcoming_split:<date>`), sent 0–2 days before (`REMINDER_DAYS_AHEAD`), only to verified users with an active salary account and at least one active rule. Not sent if a salary was confirmed in the 7 days before the expected date (the split already ran). The text says the date is an estimate, lists rules by priority, and never includes account numbers.
- **Monthly summary**: built from the ledger (`ledger.balances_at`, `ledger.period_movements`), so opening + in − out = closing is checked live (`reconciles: true`; an error is logged if it ever isn't). Sent only to users with ledger movements that month, once per user per month (dedupe key `monthly_summary:<YYYY-MM>`), committed per user so a crash resumes where it stopped. `GET /v1/me/monthly-summary?month=` shows the same numbers on demand (month to date for the current month).
- **Notifications table now, email later**: stage 8 adds the in-app `notifications` store (UNIQUE user + dedupe key) because reminders and summaries need somewhere to go. Stage 11 adds email delivery, preferences and the other events. *Alternative*: wait for stage 11 (the stage 8 jobs would have had nothing to produce).

## 2026-12-09 — Transaction history is the ledger, seen from the user's side (stage 9)
- **Decision**: `GET /v1/transactions` reads the user's ledger transactions (one per money movement, unique reference) and joins in the transfer status (payouts), the split rule/run (allocations) and the salary payment. Settlement entries (PaySplit's internal bookkeeping) are hidden. A failed transfer keeps its row (status `failed`, reason, next step) and its refund appears as a separate `reversal` row (FR-22: failed and reversed stay visible).
- **Why**: FR-27 says history, dashboard and split records must stay consistent. Building history from the ledger makes that automatic, and a duplicate provider event can't create a duplicate row because it never created a duplicate ledger transaction.
- **Alternatives**: a separate "transactions" table written alongside the ledger (two sources of truth that can drift); showing raw ledger entries (debit/credit lines are confusing for users).

## 2026-12-09 — Statements, receipts and PDFs (stage 9)
- **Decision**: statements cover one account (salary account, or one wallet) between two Lagos dates (max 366 days), with opening balance, a running balance per line and closing balance, as JSON, CSV or PDF. `reconciles` is computed on every statement. Receipts only for `successful` transactions (FR-23), as JSON or PDF, generated from the ledger record.
- **PDF library**: `fpdf2` (pure Python, no system packages needed on Render). *Not chosen*: WeasyPrint (needs Cairo/Pango system libraries), ReportLab (bigger API for the same result).
- **CSV injection** guard on every text cell; amounts are written with integer arithmetic.
- **Fees**: the user is charged ₦0.00; provider fees PaySplit absorbed are shown as `fee_paid_by_paysplit`.

## 2026-12-09 — Dashboard and data export (stage 9)
- **Dashboard** (`GET /v1/dashboard`): one call with salary account (copyable), balances (salary, available for Run Now, wallets, in transit, total), this month's received / allocated / confirmed-sent (from the same ledger summary as the monthly summary), next **expected** salary date (labelled an estimate), recent splits and transactions, unread notifications, setup prompts in onboarding order, and whether Run Now is offered (with the reason when it isn't).
- **Data export** (`POST /v1/me/export`): one JSON document of everything PaySplit holds about the user. Requires the password again (a stolen 15-minute access token alone can't take the whole history), 3 per hour, audited, `Cache-Control: no-store`. Includes the user's own account numbers unmasked (right of access, NDPR); never the password hash, token hashes, Didit links or BVN/NIN (never stored). *Alternative*: an emailed download link (needs file storage; Render free has none persistent).

## 2026-12-09 — Admin views: read-only, masked, audited (stage 10)
- **Decision**: admin views (FR-30 to FR-33) are read-only endpoints over the same records the customer API uses: platform numbers, user list with pay-in eligibility and the reason when not eligible, user detail with each wallet/beneficiary's rule and its recent results (FR-31 "was the rule executed, and what happened"), all salary transactions with filters, and one transaction with its split. The only admin writes are the existing pay-in/check/reconcile/run actions and `PATCH /v1/admin/me`.
- **Privacy**: account numbers masked for admins too, phones partly masked, and opening a user's details is audited (`admin.user_viewed`). *Alternative*: unmasked admin views (simpler, but an admin account compromise would expose every beneficiary's bank details).
- **Test vs live**: admin pay-ins are counted apart from real salary on the admin dashboard and flagged `test_payin` (FR-32).
- **Pay-in preview** uses the real split planner (`split_planner.plan`) with the user's active rules, so what the admin reviews is exactly what the split will do. It never moves money.
- **No separate admin settings store**: FR-33 asks for name, phone and password management only; those live on the admin record. Settings that change platform behaviour (limits, retry counts) stay in environment variables, so they're reviewed in code, not toggled at runtime.

## 2026-12-09 — Notification emails go through an outbox (stage 11)
- **Decision**: a notification row is written in the same transaction as the event it describes and carries its email status (`pending` → `sending` → `sent`/`failed`, or `skipped`). Emails are sent after the response by a background task and by the scheduler's `notification_emails` job; claims use `FOR UPDATE SKIP LOCKED` plus a 10-minute lease; failed sends retry (1, 5, 15, 60 min), giving up after 5.
- **Why**: an email provider outage must never undo or delay a money change, and must never lose the email either. Writing the row with the event means "notified" and "happened" can't disagree; UNIQUE (user, dedupe key) means a duplicate webhook can't email twice. Notification writes from money code run in a SAVEPOINT, so even a notification bug can't block a payment (FR-24: preferences/notifications don't change transactions).
- **Alternatives**: send the email inside the request (slow, and an outage would fail the webhook → provider retries); a message queue such as Redis/Celery (another service to host; Render free has none).
- **Delivery guarantee**: at least once. A worker that crashes after Brevo accepted the email but before recording it would send again after the lease. Rare, and better than losing a security notice.

## 2026-12-09 — Which notifications are mandatory (stage 11)
- **Decision**: mandatory (always emailed): new sign-in alerts, verification results, and a transfer that finally failed (money the user meant to send didn't arrive; they must act). Optional (default on, can be turned off): salary received, split results, insufficient funds, transfer retrying, receipts, reminders, monthly summary. In-app notifications are always kept for every kind; preferences only switch emails.
- **Why**: FR-24 distinguishes "mandatory security, legal, compliance and service notices" from optional ones. *Alternative*: let users turn everything off (they could miss a stolen-password alert or a failed rent payment).
- **New-device rule**: a sign-in alerts when no session in the last 90 days had the same user agent AND IP address. The first sign-in after sign-up isn't alerted (nothing to compare). Cost: an extra alert when a phone changes network. *Alternative*: alert on every sign-in (noisy, users learn to ignore it).
- **Retry notices**: one `transfer_retrying` per transfer, not per retry, so a flaky bank can't flood the inbox.

## 2026-12-09 — Webhooks: only a wrong signature is rejected; every signed event is recorded once
- **What happened**: Flutterwave's dashboard alerted that webhooks were failing. Render showed `POST /webhooks/flutterwave` answering 404 (19:16–19:36 UTC, before the stage 5 route was deployed) and 200 since 19:39 UTC, about every 10 minutes. Flutterwave's transaction list showed only 9 test transactions, the newest at 19:06 UTC, so the 200s were re-deliveries of old events (Flutterwave retries any non-200 answer), not new money. A 200 needs the right `verif-hash`, so they were genuinely from Flutterwave; our own GitHub cron never calls the webhook URL.
- **Decision**: once the signature is valid, the event is answered 200 and recorded in `webhook_events` (ids and status only), even if we can't act on it: unknown reference → `unmatched`; a transaction id Flutterwave says doesn't exist (HTTP 400 "No transaction was found for this id") → `unmatched_unknown_transaction`; no id → `unmatched_no_transaction_id`; unreadable body → `ignored_malformed` (deduplicated by a hash of the body); unknown transfer reference → `unmatched`. A repeat delivery is answered `duplicate` from our own records before Flutterwave is called.
- **Still not 200**: a wrong or missing `verif-hash` (401, could be forged; nothing is written), a missing secret on our side (503), and the FIRST delivery while Flutterwave's verify API is down (503 with nothing recorded, so the retry is processed normally).
- **Why**: a non-200 for something we will never act on makes Flutterwave retry it forever and makes their dashboard report us as failing. Recording it gives an operator a trace (a signed event that matches nothing can mean our data is missing something) and makes repeats recognisable.
- **Proof tooling**: `scripts/webhook_report.py` runs in a READ ONLY transaction against any database and prints the recorded events, per-payment counts (payments, salary ledger transactions, automatic splits, webhook rows: each must be 0 or 1), duplicate checks and ledger balance. Render's `webhook_received` log lines show how often each event arrived.
- **Alternatives**: answer 4xx for unknown references (Flutterwave retries, dashboard alerts); ignore without recording (no audit trail, every repeat re-runs the provider verify call).

## 2026-12-09 — Stage 12: docs generated from code, demo data and the smoke test go through the API
- **OpenAPI**: the spec stays generated by FastAPI from the code (summaries, descriptions and examples live next to each route and schema). Stage 12 adds tag descriptions in user order and a `servers` entry for the deployment, and commits a snapshot at `docs/openapi.json`. A test fails if an endpoint has no summary or an undocumented tag.
- **Postman**: generated from the spec by `scripts/export_api_docs.py` (one folder per tag, example bodies from the schemas, `{{accessToken}}` / `{{adminToken}}`, `Idempotency-Key: {{$guid}}` on money-moving POSTs). No embedded scripts, because Postman scripts are JavaScript and the project is Python-only. *Alternative*: a hand-written collection (drifts from the code); Postman's own OpenAPI import (loses the admin/user token split and the idempotency header).
- **Seed data** (`scripts/seed_demo.py`) calls the API instead of writing to the database: same validation, ownership checks, audit log and real account-name lookup as a real user, works against the live deployment without the database password, and is idempotent (existing names are kept). KYC, the salary account and the pay-in are deliberately not seeded: they are the live, real-sandbox part of the demo. *Alternative*: inserting rows directly (would bypass the rules the demo is meant to prove, e.g. a fake "approved" KYC).
- **Smoke test** (`scripts/smoke_test.py`): the main flow against a running deployment with 19 checks, including the PRD split example and a replayed pay-in webhook (Flutterwave `resend-hook` plus a signed copy) that must answer `duplicate` with still one payment and one split. It needs a human for one step, pasting the email verification link, because a real inbox is the only place the token exists; there is no test backdoor in the API. It retries 503 ("provider busy") only on calls the API makes idempotent.

## 2026-12-10 — Email verification survives click tracking: a plain-text code, and a repeat of the same link succeeds
- **What happened**: the live smoke test stopped at verify-email. With Brevo click tracking on, the copied link was Brevo's long redirect URL (our `token` query is capped at 200 characters → 422). Clicking through instead opened `GET /v1/auth/verify-email` in the browser, which used the token, so pasting it afterwards answered `400 invalid_token`.
- **Brevo**: click tracking is an account setting. The transactional API (`POST /v3/smtp/email`) has no per-message switch to turn it off (Brevo community answer; the API changelog only adds a consent flag for the open-tracking pixel), so it can't be turned off from code.
- **Decision**: (1) the verification email also shows the token as a plain-text **code** (tracking rewrites links, never text); (2) using the same unexpired verification link again after it verified the account answers 200 "verified" and changes nothing (no second audit row). Other links that were cancelled when the email got verified, expired links and unknown links still answer 400. Password-reset tokens stay strictly single-use. (3) The smoke test accepts the code, the plain link or a tracking link (it follows the redirects itself without opening the PaySplit page), and if verify fails it still tries to sign in.
- **Why it's safe**: the repeat only succeeds for the exact token that already verified this account (matched by its hash and the identical timestamp), so it reveals and grants nothing new. An email security scanner that "clicks" links first no longer breaks verification for the person.
- **Alternatives**: a confirm page with a POST button (needs HTML pages in a no-UI API); raising the 200-character limit (tracking links still hide the token); asking every user to turn off tracking in Brevo (not possible per email).

## 2026-12-10 — Payouts: ship the documented fallback; prove the success path with the real adapters
- **Decision** (Nife, Dec 10 ~8:10 AM Lagos): no sandbox can send a live transfer before the deadline, so the README states plainly what works live and what is blocked, lists all three attempts with the exact errors, and says what changes once transfers are enabled (v3: no code change; v4: adapter built and tested but never run against the real v4 API). The live demo shows the refusal path (3 refused attempts, money reversed to the salary account, split **Partially Completed**, "transfer failed" email).
- **The three attempts**: (1) Paystack test mode: transfers `HTTP 400 "You cannot initiate third party payouts as a starter business"`, virtual accounts `HTTP 403 "Dedicated NUBAN is not available for your business"`; (2) Flutterwave v3 test mode: `HTTP 400 "merchant is not enabled to make transfers."` after IP whitelisting was fixed with Fixie; support emailed Dec 9, no reply by the deadline; (3) Flutterwave v4 developer sandbox: signup page "couldn't load signup step", login loops on "Please re-authenticate to continue" (incognito, Chrome and Edge), so no keys.
- **Success-path proof**: `tests/test_payout_success_path.py` (7 tests) runs the real split engine, payout worker, ledger and webhook route through the **real** v3 and v4 adapters, with only the network replaced by `httpx.MockTransport`. For each API version: an instant `SUCCESSFUL` answer, a signed webhook confirmed by a status check, and reconciliation with no webhook. Each checks payout `success` + Flutterwave transfer id + fee, split `successful`, exact salary balance, ledger integrity, one `payout.succeeded` audit row and one receipt. A signed webhook that only *claims* success is not believed until the API agrees.
- **Why not a fake provider in production**: the brief requires real sandbox integrations; a provider that pretends to pay would make the demo green and prove nothing. Faking only the network in tests keeps the adapter code (request shape, status mapping, signature checks) under test.
- **Alternatives**: keep waiting for Flutterwave support (past the freeze); switching to another provider on deadline day (new signup and onboarding, a new adapter, and risk to money correctness for an unproven gain).
