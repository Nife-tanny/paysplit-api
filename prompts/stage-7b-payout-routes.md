# Stage 7b: get Flutterwave test payouts working (side thread, payout adapter only)

## Goal
Make real sandbox transfers possible despite the v3 test account answering "merchant is not enabled
to make transfers", without touching the split engine, ledger or scheduler.

## Context
- Stage 7 (PR 9) built payouts through Flutterwave v3, via the Fixie proxy (`FIXIE_URL`).
- Nife's laptop run of `scripts/sandbox_check.py` (Dec 9): 8 passed, 2 failed. Virtual accounts,
  pay-ins, lookup and beneficiaries work; transfers fail with "merchant is not enabled to make transfers".
- Files: `app/providers/flutterwave.py`, `app/providers/registry.py`, `app/core/config.py`,
  `scripts/sandbox_check.py`, tests, docs.

## In scope
1. Flutterwave v4 developer sandbox for payouts (X-Scenario-Key), behind the same PaymentProvider
   adapter, chosen by a setting; v3 stays for virtual accounts and pay-ins. Sign-up steps, key names.
2. Fix the false pass: `transfer_duplicate_reference` must pass only on a real duplicate refusal.
3. `scripts/sandbox_check.py` loads `.env` itself (python-dotenv), with a test.
4. Answer: do test payouts need a funded test balance, and how to fund it.
5. Draft the README/writeup note for the fallback (payouts recorded, refused, money returned).

## Out of scope
Split engine, ledger, payout worker, scheduler (stages 8-11 run in another thread on main).

## Acceptance criteria
- FR-23/FR-27/FR-28 behaviour unchanged on both routes: write before calling, check before any
  retry, never pay twice, reversal on final failure.
- v4: token caching, scenario header only in the sandbox, idempotency key from our reference,
  status check never answers "not found" unless the whole list was read, signed webhooks.
- Fixie rule kept for v4 by default; no secrets in logs or the admin setup check.
- Core code still imports no adapter (architecture test).

## Definition of done
All tests pass (with failure cases), app started and the setup endpoint + webhook called, decision
log updated, PR opened against the stage 7 branch.
