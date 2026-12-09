# Stage 10 thread prompt: admin views

## Goal
Give administrators what FR-30 to FR-33 ask for: platform numbers, a searchable user list that
says who can receive a test pay-in (and why not), full user details with each destination's rule
and results, all salary transactions with filters, a pre-pay-in review, and admin profile settings.

## Context
- Admin auth exists (stage 1): login, refresh, logout, password change/forgot/reset, GET /v1/admin/me.
- Admin pay-ins (stage 5), admin splits list (stage 6), admin payouts (stage 7), admin scheduler (stage 8).
- Built on the stage 9 branch (PR 11).

## In scope
- `GET /v1/admin/dashboard`, `GET /v1/admin/users`, `GET /v1/admin/users/{id}`,
  `GET /v1/admin/users/{id}/payin-preview`, `GET /v1/admin/salary-transactions` (+ `/{id}`),
  `PATCH /v1/admin/me`. Docs: docs/admin.md, decisions.md, recap.

## Out of scope
- Admin roles/permissions beyond "is an admin"; changing platform settings at runtime.

## Acceptance criteria
- FR-29: customer accounts can't use any admin endpoint; sensitive admin actions audited.
- FR-30: totals (users, verified, unverified, confirmed salary); search/open users; verification
  status distinguished; only verified users with an active salary account are eligible for a pay-in,
  with a clear reason otherwise; user detail with profile, verification, salary account, salary
  transactions, wallets, beneficiaries, rules and split history.
- FR-31: all salary transactions, filter by user/date/status, open one with provider reference;
  destinations masked with their linked rule (method, value, priority, status) and whether each rule
  ran and with what result; history survives edits/deletes.
- FR-32: review salary account + active rules before a pay-in; run detail shows requested/allocated per
  rule, skipped reasons, remaining, status; admin runs recorded with admin, amount, time, provider ref;
  test pay-ins not represented as live salary.
- FR-33: view/edit first name, last name, phone; password via the existing flow; changes audited.

## Definition of done
- Tests for the above incl. customer token refused, ineligible reasons, masking, audit entries,
  preview equals the real split, invalid phone 422. Full suite + ruff green; run locally; recap.
