# Payouts: how beneficiaries get paid (stage 7)

## The journey of one transfer
1. **Split** (stage 6): a beneficiary rule is funded. The money leaves the salary balance and waits in
   `payouts_in_transit`; a **payout** (the transfer instruction) is saved in the same database
   transaction, with a unique reference `psout_<hex>`. Bank details are copied into it, so editing the
   beneficiary later can't redirect money already set aside.
2. **Send**: right after the split commits, the payout worker writes the attempt down as `in_flight`
   (committed first, so a crash can never be forgotten), then calls Flutterwave `POST /transfers`
   **through the Fixie proxy**. Flutterwave usually answers "queued" (`NEW`): the payout stays `pending`.
3. **Confirm**: Flutterwave calls `/webhooks/flutterwave` with `transfer.completed`. The body is only a
   hint: PaySplit asks Flutterwave for the real status (`GET /transfers?reference=...`, through Fixie).
4. **Finish**:
   - success: the ledger settles `payouts_in_transit -> provider_cash` (plus the transfer fee, which
     PaySplit pays, never the user); the allocation becomes Successful;
   - failure: retry (see below), and after the last attempt a **reversal** entry returns the money to the
     salary account; the allocation becomes Failed (amount 0).
   The split's overall status is recomputed each time (Pending until every transfer is final).

## Statuses (Scope Appendix B)
| Status | Meaning | Final? |
|---|---|---|
| `pending` | First attempt queued, sent, or waiting for Flutterwave's answer | no |
| `retrying` | An attempt failed; another is scheduled (or in progress) | no |
| `success` | Flutterwave confirmed it | yes |
| `failed` | Gave up after 3 attempts; money returned to the salary account | yes |

Final statuses never move backwards. A provider answer that **contradicts** a final status (e.g.
"successful" for a payout we already reversed) is never applied: the payout gets a
`needs_review_reason` and appears in `GET /v1/admin/payouts?needs_review=true`.

## Retries without paying twice
- **Unsure? Ask, don't resend.** A timeout or unclear answer is recorded as `uncertain`; the next step is
  always a status check by reference, never a new transfer.
- **Same reference while unsure.** If Flutterwave has no record of a reference (and the send is older
  than 5 minutes), it is resent with the **same** reference. Flutterwave refuses a reference it already
  has, so even if our view was wrong, nobody is paid twice.
- **New reference only when sure.** After Flutterwave says an attempt failed (or we never reached it),
  the next attempt uses `<reference>_r2`, then `_r3`.
- **At most 3 sends**, waiting 1 minute, then 3 minutes. Every send and every status check is a row in
  `payout_attempts` with its outcome (FR-28).
- While Flutterwave says "pending", status checks happen after 2, 5, 15, 60 minutes, then every
  6 hours (the webhook normally arrives first; each check costs a proxy request).
- Before every send the user must still be verified and the beneficiary must still exist; otherwise the
  payout fails at once and the money is returned.

## When does the worker run?
After every split (automatic or Run Now), after an admin pay-in check, on `POST /v1/admin/payouts/run-due`,
and (from stage 8) on the scheduler. Two workers at once can't send the same payout: rows are claimed
with `SELECT ... FOR UPDATE SKIP LOCKED` plus a 2-minute lease.

## The Fixie proxy (Nife's decision)
Only Flutterwave transfer and transfer-status calls go through `FIXIE_URL`; everything else goes direct.
Missing `FIXIE_URL` = the attempt is recorded as `not_sent` with `proxy_not_configured`, retried like any
failed attempt, and after 3 attempts the money is returned. It never falls back to a direct call. The
URL holds a password: it is a `SecretStr`, never logged (the log redactor also strips `user:pass@` from
any URL). Setup: [`deploy-render.md`](deploy-render.md), "Payout proxy".

## Sandbox (test keys)
Flutterwave test transfers stay pending unless the reference ends with a mock suffix. The adapter adds
it in test mode only, from `FLUTTERWAVE_TEST_TRANSFER_MOCK`: `success` -> `_PMCKDU_1` (succeeds after
~1 minute), `failure` -> `_PMCK_ST_FDU_1` (fails after ~1 minute), `none` -> no suffix. Webhooks carry
the suffixed reference; the adapter strips it. Demo account: Access Bank `044` / `0690000031`.

## Two routes for payouts: v3 or v4 (Dec 9)
`FLUTTERWAVE_PAYOUT_API` picks which Flutterwave API sends transfers. Salary accounts, pay-ins and
name lookups always use v3. The provider name stays `flutterwave`, so the worker, ledger, webhooks
and history are identical on both routes; only `app/providers/flutterwave_v4.py` knows the difference.

| | `v3` (default) | `v4` |
|---|---|---|
| Account | the same Flutterwave test account as pay-ins | a separate v4 developer-sandbox account |
| Login | secret key | client id + secret, swapped for a 10-minute token (cached) |
| Test outcome | reference suffix `_PMCKDU_1` / `_PMCK_ST_FDU_1` | `X-Scenario-Key: scenario:successful` / `scenario:insufficient_balance` |
| Endpoint | `POST /v3/transfers` | `POST /direct-transfers` (bank details inline) |
| Same reference twice | refused as a duplicate | `X-Idempotency-Key` (from our reference) returns the first transfer |
| Status by reference | `GET /transfers?reference=` | lists recent transfers, exact match (no lookup by reference exists) |
| Reference format | ours as is | `_` becomes `-` (v4 allows letters, digits, hyphens; 6-42 long) |
| Webhook | `verif-hash` header = the secret hash | `flutterwave-signature` = base64 HMAC-SHA256 of the body |
| Proxy | Fixie, always | Fixie by default (`FLUTTERWAVE_V4_USE_PROXY=true`) |

Status on Dec 9: v3 answers `400 merchant is not enabled to make transfers.` (Nife asked Flutterwave
support to enable it). The v4 sandbox signup page doesn't load yet. Check either route with
`python scripts/sandbox_check.py flutterwave` or `... flutterwave_v4`.

**Is it a mock?** No. The scenario header and the reference suffix are Flutterwave's own sandbox
features: the request still goes to Flutterwave, is validated, gets a real transfer id and fires a
real webhook. Only the bank at the end is simulated, which is what any payments sandbox does.

**Test balance**: v3 test transfers spend the test **available** balance, which is ₦0 (pay-ins show up
in the ledger balance, about ₦510k, but are not settled into the available balance). Top it up in
the dashboard: Test mode > **Balances** > **Top up** > NGN > **Pay with Bank** > Access Bank test
account `0690000031`, OTP `12345`. This doesn't fix "not enabled to make transfers"; both are needed.
The v4 sandbox simulates the balance check with scenarios (`insufficient_balance` is one), so it
should need no funding. That is unconfirmed until the first v4 call.

## Endpoints
| What | Endpoint |
|---|---|
| My transfers (filters: `status`, `beneficiary_id`, `split_execution_id`) | `GET /v1/payouts` |
| One transfer with every attempt | `GET /v1/payouts/{id}` |
| Transfer state inside a split's breakdown | `GET /v1/splits/{id}` (`allocations[].transfer`) |
| Admin: all transfers (`status`, `user_id`, `split_execution_id`, `needs_review`) | `GET /v1/admin/payouts` |
| Admin: one transfer | `GET /v1/admin/payouts/{id}` |
| Admin: run the worker now | `POST /v1/admin/payouts/run-due` |
| Admin: check or retry one transfer now | `POST /v1/admin/payouts/{id}/reconcile` |
| Admin: is the proxy configured? (no secrets) | `GET /v1/admin/payouts/setup` |

There is no "send a transfer" endpoint: transfers only come from split runs, which already need an
Idempotency-Key (Run Now) or a unique salary payment (automatic).

## Check it on Render
1. `GET /v1/admin/payouts/setup` -> `"transfer_route": "fixie_proxy"`.
2. A verified user with a salary account, beneficiary `044 / 0690000031`, an active beneficiary rule
   (e.g. 25%). As admin, `POST /v1/admin/salary-payins` (Idempotency-Key header), wait ~30 s, then
   `POST /v1/admin/salary-payins/{id}/check` if it is still pending.
3. `GET /v1/payouts` (as the user): the transfer is `pending`, 1 attempt `accepted`.
4. After ~1-2 minutes: `success` (the webhook confirmed it). If the webhook didn't arrive,
   `POST /v1/admin/payouts/run-due` (or `/{id}/reconcile`) asks Flutterwave directly.
5. Failure demo: set `FLUTTERWAVE_TEST_TRANSFER_MOCK=failure` on Render, repeat. Each attempt fails
   after ~1 minute; call `run-due` after the wait to send the retry; after attempt 3 the payout is
   `failed` and the salary balance is back.
