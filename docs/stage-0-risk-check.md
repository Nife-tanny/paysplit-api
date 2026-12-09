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

## The payments decision

Decided by Nife on Dec 9: **Flutterwave test mode** for salary accounts and payouts
(exact Paystack errors and reasoning in `docs/decisions.md`).

## Flutterwave re-check (Dec 9, ~4 AM Lagos)

Run with `python scripts/sandbox_check.py flutterwave` (needs `FLUTTERWAVE_SECRET_KEY`;
the cloud environment needed `api.flutterwave.com` added to its allowed hosts).

| # | Check | Result | What it means |
|---|-------|--------|---------------|
| F1 | List Nigerian banks | ✅ 598 banks | Bank picker works. |
| F2 | Account-name lookup (Access `044` / `0690000031`) | ❌ `503 An error occurred. Please contact support` (3 tries) | Flutterwave's test-mode lookup is down or unsupported for this account. Paystack's lookup works, so stage 4 can use Paystack for lookup only. |
| F3 | Balance | ✅ NGN 0 | Test wallet exists. |
| F4 | **Static virtual account** (permanent, fake test BVN) | ✅ created, bank "Mock Bank" | **FR-07 salary account works.** Needs a BVN/NIN: in test mode a fake value works; never send a real one. |
| F5 | Dynamic virtual account | ✅ (one-off run) | Not needed, but available. |
| F6 | Beneficiary | ✅ first run; ❌ 503 on a repeat for the same account | Possibly a duplicate-beneficiary error shown as 503. We don't depend on it: transfers can go straight to bank + account number. |
| F7 | **Transfer** (mock success / mock failure) | ❌ `400 Please enable IP Whitelisting to access this service` | **Needs Nife**: turn on IP whitelisting in the Flutterwave dashboard and add the server IPs (see below). |
| F8 | Duplicate transfer reference | ⚠️ not testable until F7 works | |
| F9 | **Pay-in** (test-mode bank-transfer charge) | ✅ `Charge initiated`, then `successful` within 20 s | A real provider pay-in can be triggered by API. Fits the admin salary pay-in (FR-32); its `charge.completed` webhook is what confirms salary. |

Important differences from Paystack, for the adapter (stage 5/7):
- Flutterwave amounts are in **naira** (e.g. `100` = NGN 100), not kobo. The adapter converts
  at the boundary; the ledger and split engine stay in kobo.
- Payments **into** the static virtual account can't be simulated by API in test mode
  (not documented). The admin pay-in uses the bank-transfer charge instead, tagged with the
  user's reference, and goes through the same webhook and split logic.
- Webhook check: Flutterwave sends a `verif-hash` header equal to a secret hash we choose in
  the dashboard (stage 5 adds `FLUTTERWAVE_SECRET_HASH`).

### Needs Nife: turn on IP whitelisting (for transfers)
1. Flutterwave dashboard (Test mode) > **Settings** > **Whitelisted IP addresses** (some
   dashboards put it under Settings > API Keys / Security).
2. Turn whitelisting on and add:
   - **Render's outbound IPs**: Render > your service > **Connect** (top right) > **Outbound**
     tab lists them. Add every address shown. (Available once the service exists.)
   - **Your laptop's IP**, to run the check yourself: search "what is my IP" and add it.
3. Then run `python scripts/sandbox_check.py flutterwave` on your laptop (with keys in `.env`).
   F7 should pass, F8 should be refused as a duplicate.
   The cloud coding environment's outgoing IP isn't fixed, so I can't whitelist it.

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
4. **Payout and Flutterwave webhooks**: the Flutterwave receiver is built in stage 5;
   transfer webhooks are checked once IP whitelisting is on (stage 7).
