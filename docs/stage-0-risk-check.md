# Stage 0 risk check: real sandbox calls

Run on 2026-12-09 (around 3 AM Lagos time) from the cloud dev environment with
`python scripts/sandbox_check.py`. Keys came from environment variables and
were never printed. Re-run it any time; it only creates test-mode objects.

## Results

| # | Check | Result | What it means for PaySplit |
|---|-------|--------|----------------------------|
| 1 | Paystack: list Nigerian banks | ✅ 299 banks | Beneficiary bank picker works (FR-12). |
| 2 | Paystack: account-name lookup | ✅ with test bank `001` | FR-12 lookup works. Test mode allows only **3 lookups a day against real bank codes**; after that use test bank `001`. |
| 3 | Paystack: create customer | ✅ | Needed before any dedicated account. |
| 4 | Paystack: dedicated virtual account (`test-bank`) | ❌ `403 Dedicated NUBAN is not available for your business` | **FR-07 salary account is blocked on this Paystack account**, even in test mode. |
| 5 | Paystack: test balance | ✅ (grows with test pay-ins) | |
| 6 | Paystack: create transfer recipient | ✅ | Beneficiaries can be registered with Paystack. |
| 7 | Paystack: transfer | ❌ `400 You cannot initiate third party payouts as a starter business` | **Payouts to beneficiaries (stage 7) are blocked**, even in test mode. Paystack only allows transfers for *registered* (CAC) businesses. |
| 8 | Paystack: duplicate transfer reference | ⚠️ not testable (transfers blocked) | |
| 9 | Paystack: verify transfer by reference | ⚠️ not testable (transfers blocked) | |
| 10 | Paystack: pay-in via Charge API + test card | ✅ `success` (but the first call after idle sometimes returns **504 after 30 s**, and Paystack records it as abandoned) | A real, provider-confirmed pay-in can be created by API, which fits the admin pay-in (FR-32). The 504s prove we must treat provider timeouts as "uncertain" and verify before retrying. |
| 11 | Didit: create KYC session (sandbox) | ✅ `201`, status `Not Started`, hosted URL returned | Stage 3 flow works on a $0 sandbox balance. Didit's docs say sandbox sessions are free and not charged. |
| 12 | Didit: read decision | ✅ `200`, status `Not Started` | Lets us reconcile KYC if a webhook is missed. |

Other findings:

- **Network**: the cloud environment allowed `didit.me` but the API is on
  `verification.didit.me`; that exact host was added to the environment's
  allowed list.
- **Neon from the cloud dev box**: not reachable (the box only allows HTTPS
  through a proxy, and Postgres uses its own protocol on port 5432). This only
  affects the coding environment: tests use a local Postgres (and GitHub
  Actions uses a Postgres service container); Render will reach Neon normally.
- **Render free tier** (checked in Render's docs): sleeps after 15 minutes with
  no inbound traffic, takes about 1 minute to wake, 750 free hours a month,
  **no outbound SMTP** (so Brevo must be called over its HTTPS API), no free
  cron jobs, and no pre-deploy command on the free plan (migrations will run
  in the start command).
- **Didit webhooks**: 5 second timeout and only 2 retries (after ~1 and ~5
  minutes). A sleeping Render instance can miss the first delivery, so the
  keep-alive ping matters, and stage 3 also re-checks pending sessions with
  the decision API.

## The payments decision (needs Nife)

Paystack blocks the two most important payment features (dedicated salary
account and transfers) for "starter" (unregistered) businesses. Both are
required by the brief. Options are in `docs/decisions.md` under
"OPEN: payment provider for salary accounts and payouts".

## Webhook checks left for the morning (need the deployed URL)

1. **Paystack pay-in webhook**: in Paystack (Test mode) set the webhook URL to
   `https://<render-url>/webhooks/paystack`, then run
   `python scripts/sandbox_check.py paystack`. The test-card charge should
   produce a `charge.success` webhook: Render logs should show
   `"event": "webhook_received", "provider": "paystack", "event_type": "payin.confirmed"`.
2. **Didit KYC webhook**: in the Didit console (sandbox app) add the webhook
   URL `https://<render-url>/webhooks/didit`, copy its secret into Render as
   `DIDIT_WEBHOOK_SECRET`, run `python scripts/sandbox_check.py didit`, open the
   hosted URL it creates and finish the sandbox flow. Render logs should show
   `"provider": "didit", "event_type": "kyc.updated"` with the status.
3. **Forged webhook is rejected**: `curl -i -X POST https://<render-url>/webhooks/paystack -d '{}'`
   must return `401`.
4. **Payout webhooks** (`transfer.success` / `transfer.failed`): blocked until
   the payments decision is made.
