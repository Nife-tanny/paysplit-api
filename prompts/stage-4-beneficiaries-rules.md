# Stage 4 thread prompt: beneficiaries + account-name lookup + split rules + expected salary date

## Goal
Let a user set up WHERE their salary will go: save beneficiaries (bank accounts, with the account
holder's name checked by a provider), create split rules for wallets and beneficiaries (drafts first,
activation after KYC), and set the day they expect salary. No money moves in this stage.

## Context
- Stages 0–3 are merged into `main` (auth, ledger + wallets, profile + KYC + eligibility + limits).
  This stage branches from `main`.
- Ports: `AccountNameResolver` (`app/providers/account_lookup.py`) with Flutterwave and Paystack
  adapters; `PaymentProvider` (`app/providers/payments.py`). Eligibility: `require_eligible(RestrictedAction.X)`.
- Flutterwave test lookup recovered Dec 9: `044 / 0690000031` → "Forrest Green" (demo beneficiary).
- Nife's lookup design (Dec 9): Flutterwave is the active resolver, Paystack the fallback; cache resolved
  names in the database so each account is looked up once; if both fail, save the beneficiary as
  "name unverified" instead of blocking; record it in the decision log.
- Source of truth: PRD v1.2 FR-08, FR-12, FR-13, FR-14–FR-17 (FR-18–FR-20 are the engine, stage 6), FR-06.

## In scope
- `GET /v1/banks` from the payment provider (cached; built-in fallback list).
- `POST /v1/beneficiaries/resolve-account`, beneficiary CRUD (archive on delete), `POST .../verify-name`.
- Lookup chain + cache table + per-user and per-IP rate limits; account numbers masked everywhere.
- Split rules: create (draft), list in execution order with status filter and active totals, review (GET),
  edit, activate (`confirm: true`, KYC required), pause, resume, delete (archive). One rule per destination.
- Expected salary day (1–31) with next date in Lagos time, clamped to the month end; display only.
- Wallet detail shows its rule; wallets/beneficiaries with a rule can't be deleted.

## Out of scope
- Running rules (split engine, Run Now, FR-18–FR-20): stage 6. Transfers to beneficiaries: stage 7.
- Beneficiary transfer history (FR-13 recent transfers): stage 7/9. "Salary awaited" on the dashboard: stage 9.
- Notifications for beneficiary changes: stage 11.

## Acceptance criteria
- FR-12: required fields validated; supported bank + 10-digit account; name looked up and shown before
  saving; invalid accounts blocked with an actionable message; no transfer on save; masked account
  numbers; critical (account) changes revalidated; deleting keeps history.
- FR-13: detail shows category, bank, masked number, account name, narration, date added, linked rule.
- FR-14: one destination + one allocation method per rule; one rule per destination (second → error that
  names the existing rule); rule can't execute until eligibility is met.
- FR-15: fixed or percentage of the original salary; priority 1–10, ascending, ties by creation time;
  list shows priority order; priority can be changed.
- FR-16: review shows all fields; explicit confirmation; invalid values blocked; KYC incomplete blocks
  with an explanation; saving a draft moves no money.
- FR-17: filter All/Active/Paused/Draft; edit, pause, resume, delete; delete keeps history; a rule that
  can't run is not shown as operational.
- FR-08: day 1–31, last day for short months, editable, never triggers a split.

## Definition of done
- Tests pass locally and in CI, including: lookup cache (one provider call per account across users),
  outages (unverified save, not cached), not-found, duplicates (sequential and concurrent), the 100%
  cap under concurrent activation, KYC-gated activation, user A can't touch user B's data, unauthenticated
  calls refused, rate limits.
- App started and every new endpoint called, with one REAL Flutterwave lookup of the demo account.
- Each acceptance criterion marked met / not met; deploy check marked untested if the deploy isn't up.
- `docs/decisions.md`, `docs/split-rules.md`, README and OpenAPI descriptions updated; recap written.
