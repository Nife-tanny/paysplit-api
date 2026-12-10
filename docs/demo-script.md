# Demo script (target 4:45, hard limit 5:00)

Follows Nife's demo outline. Each section has what to show, the exact calls, and one or two
sentences to say in your own words. Nothing is typed live except where typing shows a feature:
the demo user, wallets, beneficiary and rules come from the seed script.

**On screen:** Swagger at `/docs` (or a terminal with curl), the Render logs, your Gmail inbox,
GitHub (README, Actions). The shell variables (`$BASE`, `$AUTH`, `$ADMIN`, ids) come from
`source scripts/demo_env.sh` (below); `AUTH`-style variables are whole headers, used as `-H "$AUTH"`.

## Before you record (about 40 minutes ahead, not on camera)

The refused transfer needs about 20–30 minutes to finish (3 attempts, picked up by the scheduler
every 10 minutes), so the "money returned" moment uses the smoke3 user from this morning, whose
Mum payout already failed 3 times and was returned.

**One step:** in Git Bash, from the repo folder with the venv active:

```bash
source scripts/demo_env.sh
```

It wakes the API, seeds the demo user (`nifetanny+demo@gmail.com`: wallets, Mum, the four rules as
drafts), signs in the demo user, the admin, smoke2 and smoke3, and keeps everything as variables
without showing them: `BASE`, `AUTH`, `ADMIN`, `AUTH_B` (smoke2), `AUTH_R` (smoke3), `DEMO_USER_ID`,
`WALLET_ID`, `RENT_WALLET_ID`, `CAR_WALLET_ID`, `EMERGENCY_WALLET_ID`, `MUM_BENEFICIARY_ID`,
`RULE_RENT_ID`, `RULE_MUM_ID`, `RULE_CAR_ID`, `RULE_EMERGENCY_ID`, `SMOKE3_SPLIT_ID`, `SMOKE3_PAYOUT_ID`.

- Passwords are asked hidden (Enter skips one), or read from `.env`: `SEED_DEMO_PASSWORD`,
  `SMOKE_ADMIN_EMAIL`, `SMOKE_ADMIN_PASSWORD`, `DEMO_SMOKE2_PASSWORD`, `DEMO_SMOKE3_PASSWORD`.
- The first time, if the demo account doesn't exist, it offers to create it and asks you to paste
  the **code** from the verification email (copy it, don't open the link).
- Access tokens last 15 minutes: run it again right before you record (about 10 seconds).

**smoke2 / smoke3 passwords:** the smoke test made a random password for each run and never saved
or printed it, so reset them once (the reset email shows a plain-text code):

```bash
curl -s -X POST $BASE/v1/auth/password/forgot -H 'content-type: application/json' -d '{"email":"nifetanny+smoke3@gmail.com"}'
# paste the code from the "Reset your PaySplit password" email, and pick a new password:
curl -s -X POST $BASE/v1/auth/password/reset -H 'content-type: application/json' \
  -d '{"token":"<code>","new_password":"<new password>","confirm_password":"<new password>"}'
```

Same for `nueltanny+smoke2@gmail.com` (that inbox). Then put the new passwords in `.env` as
`DEMO_SMOKE2_PASSWORD` / `DEMO_SMOKE3_PASSWORD`, or type them when asked.

Also: `.env` has `FLUTTERWAVE_SECRET_HASH` (same value as on Render) for the signed replay. Open tabs:
README, `/docs`, Render logs, Gmail, the latest green GitHub Actions run, the Postman collection.

## 0:00–0:30 · Intro and architecture

Show the README top ("Live API" and the table), then scroll to "Approach".

> Say: PaySplit takes a confirmed salary and routes it into savings wallets and bank transfers
> using the user's rules. It's Python and FastAPI on Render, with Didit for KYC and Flutterwave for
> payments behind adapter interfaces, and every naira movement is a balanced double-entry ledger entry
> in whole kobo.

## 0:30–1:15 · Onboarding and the KYC gate

1. Gmail: show the verification email the seed sign-up produced (the plain-text code). `GET /v1/me`:
   email verified, profile done, KYC not started.
2. `POST /v1/split-rules/$RULE_RENT_ID/activate` → **403 `kyc_required`**. (Money can't move until KYC
   is approved: rules can't be activated, Run Now and transfers are refused, by the server.)
3. `POST /v1/kyc/sessions` → open the Didit `url` for two seconds (BVN/NIN + liveness page). Then
   `python scripts/kyc_simulate.py <session_id> Approved`, and `GET /v1/kyc` → `approved`. Optional:
   the Render log line `webhook_received ... didit ... applied`.

> Say: before verification a user can set things up, but nothing that moves money, and that's enforced
> by the API, not a screen. The KYC result arrives by a signed webhook, and a late or repeated event
> can't move a decided status backwards.

*Skip on the day:* the "no match" → Action required case. Didit's simulate tool can't produce it (only a
real hosted-page run with the "no match" scenario can), and it costs 30+ seconds. Mention it in one
clause if you like: "a failed lookup becomes Action required so the user can retry".

## 1:15–2:00 · Setup: wallets, beneficiary, rules

1. `GET /v1/wallets` → Rent, Car, Emergency (seeded).
2. **Live, because it shows a feature:** `POST /v1/beneficiaries/resolve-account` with
   `{"bank_code": "044", "account_number": "0690000031"}` → **"Forrest Green"** from Flutterwave's lookup.
   Then `GET /v1/beneficiaries` → Mum, account number masked `******0031`.
3. `GET /v1/split-rules` → Rent ₦100,000 fixed (priority 1), Mum 25% (2), Car ₦120,000 fixed (3),
   Emergency 10% (4). Activate them: `POST /v1/salary-account` first (Flutterwave static virtual account),
   then `POST /v1/split-rules/$RULE_RENT_ID/activate`, and the same for `$RULE_MUM_ID`, `$RULE_CAR_ID`, `$RULE_EMERGENCY_ID`.
4. **10 seconds, security:** `curl -s -H "$AUTH_B" $BASE/v1/wallets/$WALLET_ID` → **404**.

> Say: rules mix fixed amounts and percentages with priorities; percentages always use the original
> salary. The beneficiary's name comes from the bank lookup, and another user asking for this wallet
> gets a 404, so they can't even learn it exists.

## 2:00–3:00 · Salary arrives: the automatic split

1. As admin (`KEY` = any new value, e.g. `KEY=demo-$(date +%s)`):
   ```bash
   curl -s -X POST $BASE/v1/admin/salary-payins -H "$ADMIN" -H "Idempotency-Key: $KEY" \
     -H 'content-type: application/json' -d '{"user_id":"'$DEMO_USER_ID'","amount_kobo":25000000}'
   ```
   Send the **same command again** → same pay-in id (10 seconds, worth it).
2. Wait about 20–30 seconds (talk over it), then `GET /v1/salary-payments` → confirmed ₦250,000.
3. `GET /v1/splits/{id}`: Rent ₦100,000 successful · Mum ₦62,500 pending transfer · **Car skipped:
   requested ₦120,000, available ₦87,500** · Emergency ₦25,000 · **₦62,500 stays** in the salary account.
4. `GET /v1/admin/ledger/integrity` → `ok: true`, 0 unbalanced.

> Say: Flutterwave's webhook is only a hint; the salary is credited after Flutterwave's verify API
> confirms it. Rules run in priority order, a fixed rule that can't be fully funded is skipped, never
> half-paid, with both amounts recorded, and the leftover stays in the salary account.

## 3:00–3:40 · Idempotency: the signed webhook replay (smoke check 19)

1. `GET /v1/admin/salary-payins?user_id=<demo user id>` → copy `provider_transaction_id` and `reference`.
2. Send a signed copy of that same webhook (Git Bash, from the repo folder):
   ```bash
   HASH=$(grep '^FLUTTERWAVE_SECRET_HASH=' .env | cut -d= -f2-)
   curl -s -X POST $BASE/webhooks/flutterwave -H "verif-hash: $HASH" -H 'content-type: application/json' \
     -d '{"event":"charge.completed","data":{"id":<provider_transaction_id>,"tx_ref":"<reference>","status":"successful"}}'
   ```
   → `"outcome": "duplicate"`. `GET /v1/splits` → still **one** split.
3. **5 seconds:** the same curl with `verif-hash: wrong` → **401**.
4. `python scripts/webhook_report.py` → per-payment counts all 1, "exactly-once holds (0 problems)".
   (Or show the rehearsal smoke test's "[PASS] Replayed webhook answered 'duplicate'" line.)

> Say: providers do re-send webhooks; Flutterwave re-sent ours for hours on day one. Every copy after
> the first is answered duplicate, and one split per salary payment is a database unique constraint,
> so even simultaneous copies can't run it twice. Only a wrong signature is rejected.

## 3:40–4:15 · Payout failure handled: money returned

Switch to the rehearsal user (`AUTH_R`).

1. `curl -s -H "$AUTH_R" $BASE/v1/payouts/$SMOKE3_PAYOUT_ID` → 3 attempts (`psout_...`, `_r2`, `_r3`), each `failed` with Flutterwave's
   "merchant is not enabled to make transfers", status **failed**.
2. `curl -s -H "$AUTH_R" $BASE/v1/splits/$SMOKE3_SPLIT_ID` → **Partially Completed**. `GET /v1/balances` → salary account back to ₦125,000
   (₦62,500 left over + ₦62,500 returned).
3. Gmail → the "transfer failed" email (mandatory, always sent).
4. Optional, 5 seconds: `python scripts/scheduler_status.py` → `payout_reconciliation` running every 10
   minutes (that's what retried it).

> Say: three providers refused live transfers for account reasons: Paystack for unregistered businesses,
> and Flutterwave's v3 and v4 sandboxes. It's documented with the exact errors in the README. PaySplit
> still sends the real call, retries, then returns the money with a new reversal entry, so nothing is
> lost and the ledger balances. The success path is proven by tests through the real adapters.

## 4:15–4:45 · Records and quality

1. `GET /v1/transactions` (demo user) → the movements; open one receipt:
   `GET /v1/transactions/{id}/receipt.pdf`.
2. `GET /v1/statements?from=2026-12-01&to=2026-12-31&format=csv` (or `format=pdf`).
3. GitHub Actions: the latest green run (622 tests). Then `/docs` and the Postman collection file.

> Say: history, receipts and statements all come from the ledger, so they can't disagree with the
> balances. There are 622 automated tests, including duplicates, concurrency, insufficient funds and
> cross-user access, and the spec is generated from the code so a frontend team can trust it.

## Backup answers (likely questions)

- *Why integer kobo?* Floats can't represent 0.10 exactly; integers can't drift. Rounding is down and
  the leftover stays in the salary account.
- *What if Render is asleep when a webhook arrives?* Flutterwave retries non-200 answers, and the
  scheduler reconciles pending pay-ins and payouts and catches missed splits every 10 minutes.
- *Why isn't the expected salary date a trigger?* The PRD says only a confirmed pay-in triggers a split;
  the date drives reminders only.
- *What changes when transfers are enabled?* v3: Flutterwave enables test transfers, I fund the test
  balance, no code change. v4: the adapter is already built (`app/providers/flutterwave_v4.py`, switched
  on with `FLUTTERWAVE_PAYOUT_API=v4`) and unit-tested against Flutterwave's documented answers, but it
  has never run against the real v4 API because I couldn't get keys, so expect small fixes once it does.
  See the README payouts section.
- *Run Now?* `POST /v1/splits/run-now/preview` then `/run-now` with an `Idempotency-Key`; it only uses
  unallocated money and is recorded separately from automatic runs.
