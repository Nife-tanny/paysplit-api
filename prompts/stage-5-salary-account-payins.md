# Stage 5 thread prompt: salary collection account + pay-in webhook + admin pay-in

## Goal
Give every verified user a real place to receive salary (a Flutterwave static virtual account),
and record incoming salary in the ledger exactly once, only after the provider confirms it.
Let an admin send a real test pay-in so the whole flow can be demonstrated.

## Context
- Stages 0–3 are merged; stage 4 (beneficiaries, split rules, salary date) is PR 6. This branch
  is based on the stage 4 branch (retarget to `main` after PR 6 merges).
- Ports: `PaymentProvider` (`app/providers/payments.py`), `VerificationProvider` (Didit). Ledger:
  `ledger.record_salary_receipt`. Eligibility: `RestrictedAction.RECEIVE_SALARY`. Limits:
  `limits.payin_within_limit` (₦20m per pay-in for tier 1).
- Nife's decision (Dec 9): fetch the BVN or NIN from the Didit decision API at account creation,
  in memory only, never stored or logged; send `nin` for NIN users (Flutterwave test mode accepts
  it); answer "re-verify with BVN" only if Didit gives no number.
- Flutterwave findings (Dec 9): static VA with `is_permanent` works in test mode ("Mock Bank");
  amounts are in naira; a repeated `tx_ref` creates a second account; the `bank_transfer` charge
  completes by itself in ~20 s; the webhook carries the secret hash in the `verif-hash` header.
- Source of truth: PRD v1.2 FR-07, FR-32 (pay-in half), FR-05/FR-06 (eligibility, limits).

## In scope
- `GET/POST /v1/salary-account` (status, next step, account name/number/bank; one per user).
- `POST /webhooks/flutterwave`: verify the hash, store the event once, verify the transaction
  with Flutterwave's API, credit the ledger once (provider fees to their own ledger account).
- `GET /v1/salary-payments` for the user.
- `POST /v1/admin/salary-payins` (Idempotency-Key), `POST /v1/admin/salary-payins/{id}/check`,
  `GET /v1/admin/salary-payins`.
- Render/env docs: `FLUTTERWAVE_SECRET_HASH`, Flutterwave webhook registration.

## Out of scope
- Running the split after a pay-in (stage 6). Payouts (stage 7). Scheduled reconciliation of
  pending pay-ins (stage 8). Admin user detail views (stage 10). Notifications (stage 11).

## Acceptance criteria
- FR-07: account only after KYC; name, number and bank shown; pending/failed show status and next
  step; payments recorded against the right user; not available for splitting until provider +
  ledger confirmation; duplicate notifications never create duplicate transactions.
- FR-32: only verified users with a provisioned account; real provider event flow; each pay-in
  recorded with user, amount, admin, time, provider reference and result; never shown as
  succeeded before confirmation; isolated to test mode.
- Security: webhook hash checked in constant time; BVN/NIN never stored or logged; user A can't
  see user B's account or payments; admin endpoints need an admin token.

## Definition of done
- Tests for: duplicate and concurrent webhooks, wrong/missing hash, verify outage + retry,
  failed/unknown payments, over-limit pay-in, concurrent account creation, idempotency key replay
  and reuse, unauthorized access.
- Full suite + ruff green; app started and every new endpoint called against real Flutterwave test
  mode; decisions logged; OpenAPI descriptions updated; recap with the 5 parts.
