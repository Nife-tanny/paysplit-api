# Demo script (3–5 minutes)

The brief asks for "a short demo (3–5 minutes) showing the key flows working end to end". This
script shows the graded things in order: money correctness, idempotency, security, real sandbox
integrations, and the reasoning behind them. Times are targets; the spoken lines are suggestions
to put in your own words.

**Tools on screen:** a terminal (curl or the smoke test), Swagger at `/docs`, and the Render logs.

## Before you record (10 minutes, not on camera)

1. Wake the service: open https://paysplit-api-m3xg.onrender.com/health (the free plan sleeps).
2. Seed the demo user (profile, wallets, Mum, the four PRD rules as drafts):
   `python scripts/seed_demo.py --base-url https://paysplit-api-m3xg.onrender.com --email you+demo@gmail.com --signup`
3. Have your admin login ready (`scripts/create_admin.py`, done once) and a second, already
   verified user for the "user A can't see user B" check (any smoke-test user works).
4. Sign in as the demo user and keep `TOKEN` / `ADMIN` ready in the shell ([`api-examples.md`](api-examples.md)).
5. Optional safety net: record one full `python scripts/smoke_test.py` run beforehand. If a
   sandbox is slow on the day, show that recording for steps 3–5.

## 0:00–0:30 · What PaySplit is and how it's built

Show the README's top and `/docs`.

> "PaySplit takes a confirmed salary and splits it into savings wallets and bank transfers using
> the user's rules. It's a FastAPI and Postgres API on Render. Money is always whole kobo, every
> movement is a balanced double-entry ledger transaction, and Didit and Flutterwave sit behind
> provider interfaces, so the split engine never talks to a provider directly."

## 0:30–1:15 · Onboarding and the KYC gate

1. `GET /v1/me` for the seeded user: profile done, KYC not started, four draft rules.
2. Try `POST /v1/split-rules/{id}/activate` → **403 `kyc_required`**.
3. `POST /v1/kyc/sessions` → show the Didit `hosted_url` (open it briefly), then
   `python scripts/kyc_simulate.py <session id> Approved`. Show `GET /v1/kyc` → `approved`, and the
   `webhook_received` line for `didit` in Render logs.

> "Before verification you can set things up, but nothing that moves money. The server enforces
> that, not a UI. The result comes back by a signed webhook, and a late or duplicate event can't
> move a decided status backwards."

## 1:15–2:30 · Salary in, split once (the core money flow)

1. `POST /v1/salary-account` → a Flutterwave static virtual account. Activate the four rules.
2. As admin: `POST /v1/admin/salary-payins` with `amount_kobo: 25000000` and an `Idempotency-Key`.
   **Send the exact same request again** → same pay-in id.
3. After ~30 s: `GET /v1/salary-payments` → confirmed ₦250,000; `GET /v1/splits/{id}`:
   Rent ₦100,000 successful · Mum ₦62,500 pending transfer · **Car skipped: requested ₦120,000,
   available ₦87,500** · Emergency ₦25,000 · **₦62,500 stays** in the salary account.

> "The salary is only credited after Flutterwave's verify API confirms it: the webhook is a hint,
> never the source of truth for the amount. Rules run in priority order, percentages use the
> original salary, and a fixed rule that can't be fully funded is skipped, never half-paid, with
> both amounts recorded."

## 2:30–3:15 · Duplicates can't double-pay (idempotency)

1. Replay the pay-in webhook: Flutterwave's resend
   (`POST https://api.flutterwave.com/v3/transactions/<id>/resend-hook`, done by the smoke test) or
   the Render log line showing `"outcome": "duplicate"`.
2. `GET /v1/splits` → still **one** split. Show `python scripts/webhook_report.py`: each count 1,
   "exactly-once holds (0 problems)".

> "Flutterwave really did re-send events to us, for hours. Every copy after the first is answered
> 'duplicate'. One split per salary payment is a database unique constraint, so even five copies
> arriving at the same moment produce one split. That's tested."

## 3:15–4:00 · Transfers, failures and the ledger

1. `GET /v1/payouts/{id}` for Mum: each attempt with its reference and Flutterwave's answer.
2. `GET /v1/admin/ledger/integrity` → `ok: true`, debits = credits.

> "Flutterwave's test account refuses transfers until they enable it. PaySplit records each
> attempt, checks before any retry, retries with new references, and after three refusals returns
> the money with a reversal entry. Nothing is lost or counted twice, and the ledger still balances."

(If transfers get enabled before the demo, show the transfer succeeding instead.)

## 4:00–4:40 · Security in 40 seconds

1. User B's token on user A's wallet → **404**. A user token on `/v1/admin/users` → refused.
2. A webhook with a wrong `verif-hash` → **401**.
3. Eleven quick wrong logins → **429** with `Retry-After`.
4. `GET /v1/beneficiaries` → account numbers masked; mention the audit log and that BVN/NIN is never stored.

> "Every endpoint checks ownership, admins are a separate account type created only from the
> command line, and sensitive actions are in an audit log the database won't let anyone edit."

## 4:40–5:00 · Close

Show `docs/decisions.md` and the green GitHub Actions run.

> "Every decision, and what I didn't choose, is in the decision log. There are over 500 automated
> tests, including duplicate webhooks, concurrent requests, insufficient funds and cross-user
> access, and the smoke test runs the whole flow against the live URL."

## Backup answers (likely questions)

- *Why integer kobo?* Floats can't represent 0.10 exactly; integers can't drift.
- *What if Render is asleep when Flutterwave calls?* Flutterwave retries non-200 answers; the
  scheduler also reconciles pending pay-ins and payouts and catches missed splits.
- *Why is the expected salary date not a trigger?* The PRD says only a confirmed pay-in triggers a
  split; the date only drives reminders.
