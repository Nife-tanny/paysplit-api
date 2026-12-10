# PaySplit-api

PaySplit sends a user's already confirmed salary into savings wallets and external beneficiaries, according to split rules the user has already defined.

## Language and framework

### Python 3.13 + FastAPI

I used Python because I'm more familiar with it. Almost everything is Python: API, engine, scripts, seed data, tests. Just the config files use other formats.

The brief requires an OpenAPI spec that a frontend team can build against, so the spec can't drift from the code, and FastAPI generates the OpenAPI spec from the code.

I didn't use Go, though I know the basics, because auth, ORM and migrations would take longer than the time given. I didn't use Node/TypeScript because I've not worked with them yet.

## Database and the money model

### PostgreSQL on Neon

- I used PostgreSQL because money code needs row locks, unique constraints, transactions and triggers, and these stop things like double payments, not just the Python code.
- I used Neon because it's free hosted Postgres in the same AWS region as the Render service, so queries are fast. I didn't use Render's free Postgres because it expires after a while.
- SQLAlchemy 2: the standard Python ORM. I used sync code because it's easier to read and explain than async, and FastAPI runs it in a thread pool.
- Alembic migrations: versioned scripts that change the database structure so every environment has the same schema. They run when the app starts because Render's free plan has no predeploy step.
- Money is stored as whole kobo, never floats, so totals always add up. Rejected: floats, because floats can't store values like 0.1 exactly.

## Hosting and scheduling

I used Render because it runs a normal long-lived Python server, which webhooks need. It deploys from GitHub on every push, and I could pick a region close to Neon's, which happened to be the closest region to Lagos. I didn't use Vercel because it's serverless, with no long-running server or reliable cron on the free plan.

GitHub Actions cron was the first trigger, but GitHub never ran it on schedule. I switched to cron-job.org. I enabled POST tick and GET /health every ten minutes.

Fixie: a free static outbound IP, because Flutterwave wants known IPs and Render's free plan has no fixed outbound IP, only shared ranges that Flutterwave's whitelist won't accept. I chose Fixie's free plan over QuotaGuard.

GitHub Actions (CI): runs the whole test suite on every push, so a broken PR shows up before I merge it.

## KYC sandbox: Didit

I tried Dojah and Prembly first, but both required business emails. I used Didit because it's on the scope's provider list, has a free sandbox and supports Nigerian NIN/BVN lookups plus liveness.

## Payment sandbox: Flutterwave

- I tried to use Paystack at first, but Paystack refuses features like transfers and virtual accounts, even in test mode, for a starter unregistered business. I kept it only as a fallback for account name lookup.
- I used Flutterwave because its test mode creates static virtual accounts, runs test pay-ins, sends webhooks and resolves account names. Its test account still refuses transfers ("merchant is not enabled") and the v4 sandbox signup is broken, so I shipped a documented payouts fallback instead of faking transfers.

## Email: Brevo

I used Brevo because of the free tier, and it sends over an HTTPS API. I didn't need Mailtrap because Brevo's emails reached the real inbox.

## Security choices my cybersecurity background helped with

- For passwords I used the Argon2id hashing algorithm, following OWASP's guidance: slow, memory-hard, salted.
- Auth: short-lived JWT access tokens + refresh tokens tied to sessions that can be revoked, and rate limiting on login and other sensitive endpoints.
- Webhooks: signatures are checked, and the salary is only credited after Flutterwave's verify API confirms it, never just because a webhook arrived.
- BVN/NIN is fetched from Didit only when needed and never stored.

## Testing

- pytest, 622 tests, including the failure cases: insufficient funds, duplicate webhooks, retries, concurrent requests, and user A trying to touch user B's data.
- ngrok to test webhooks locally, plus a live smoke test script against the deployed API.

## How I worked

### Coding agent + my role

- Tool: Claude Code (cloud threads), a stage per thread, a branch and pull request per stage.
- Rejected: writing all the code by hand, because a full money API with auth, ledger, webhooks and scheduler wasn't realistic in 3 days.
- My role: I set the rules and stage order, made the product and provider decisions, did every sandbox signup and dashboard setting, reviewed and merged each PR, ran the live smoke tests and caught problems like a false-passing sandbox check, a Brevo tracking-link failure and the GitHub scheduler that never fired. I also made decisions myself, including Flutterwave over Paystack, Fixie's free plan over QuotaGuard, "name unverified" instead of blocking, KYC lookup failures as "action required", fetching BVN/NIN from Didit but never storing it, and shipping the documented payouts fallback instead of faking transfers.

## With more time or in production

- Turn on real transfers once Flutterwave enables them (v3 needs only a funded balance, no code change).
- A paid host that doesn't sleep, and a proper job queue instead of a 10-minute cron.
- MFA for users and admins.
