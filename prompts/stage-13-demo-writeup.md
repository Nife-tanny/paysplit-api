# Stage 13 thread prompt: payouts fallback, success-path tests, demo script, writeup outline

## Goal
Close the project for submission: prove the payout success path with tests, state plainly in the
README what runs live and what the sandboxes block, and give Nife a demo script and a writeup outline
(facts and decisions, not prose) to present in their own words.

## Context
- PRs 1–19 merged to main; live at https://paysplit-api-m3xg.onrender.com. Code freeze 9 AM Lagos, Dec 10.
- Live smoke test 18/18 (Dec 10); webhook_report 0 problems; cron-job.org ticks every 10 minutes.
- Payouts: Paystack, Flutterwave v3 and Flutterwave v4 all refuse or block live transfers (Nife's final
  decision, Dec 10: ship the documented fallback). Draft: notes/payouts-fallback-readme-draft.md.
- Files: tests/test_payouts.py, tests/test_flutterwave_transfers.py, tests/test_flutterwave_v4_payouts.py,
  app/services/payouts.py, app/providers/flutterwave.py, app/providers/flutterwave_v4.py, README.md,
  docs/demo-script.md, docs/decisions.md.

## In scope
- Confirm every PR is merged; list anything open.
- Success-path tests through the real v3 and v4 adapters (only the network faked): instant success,
  signed webhook + status check, reconciliation without a webhook.
- README section "Payouts: what works live and what's blocked" (three attempts with exact errors,
  what changes once transfers are enabled).
- Demo script (3–5 min) matching Nife's outline, with the refused transfer → money returned and the
  signed webhook replay (smoke check 19).
- Writeup outline with facts and decisions per section, drawn from docs/decisions.md.

## Out of scope
- New features, provider changes, the writeup prose itself.

## Acceptance criteria
- FR-20 / FR-27 / FR-28: a successful transfer is recorded (provider id, fee), the payout is `success`,
  the split is `successful`, the ledger balances, one receipt (FR-24) and one audit entry; tested for v3 and v4.
- A webhook claiming success is not believed until the provider's API confirms it.
- README lists all three attempts with the exact errors and the no-code-change switch-on steps.

## Definition of done
Full test suite output shown, live health + one real call, decision log updated, PR opened.
