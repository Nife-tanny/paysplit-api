# Stage 3 thread prompt: profile + KYC (Didit) + eligibility + tiered limits

## Goal
Let a user finish onboarding: save their country and phone, verify their identity (BVN or NIN +
liveness) through Didit's hosted page, and have the backend enforce what an unverified user may and
may not do. Propose and enforce tiered limits (unverified vs verified) that later stages call.

## Context
- Stage 0 (PR #1, merged): provider ports, region router, Didit `handle_webhook` (signature check
  only, a probe), `scripts/sandbox_check.py didit` (real session created on a $0 sandbox).
- Stage 1 (PR #2): PostgreSQL + Alembic, auth, audit log, admin auth. Stage 2 (PR #3, branch
  `claude/project-thread-ukivup`): ledger + wallets. This stage's branch is based on stage 2's and
  its PR targets it (retarget to `main` once PRs 1–3 merge).
- Source of truth: PRD v1.2 FR-02, FR-03, FR-04, FR-05, FR-06, §9.5; Scope §3 (KYC, tiered limits,
  region router), Appendix B (VerificationProvider, normalized statuses); Backend brief
  ("disbursement is blocked until a user is verified; unverified users face tiered limits").
- Files: `app/providers/didit.py`, `app/providers/types.py`, `app/providers/verification.py`,
  `app/providers/registry.py`, `app/api/webhooks.py`, `app/api/users.py`, `app/models/user.py`.
- Didit API host `verification.didit.me`; webhook signature `X-Signature-V2` + `X-Timestamp`.
  Neon is unreachable from the cloud box: tests use local Postgres. Deploy is pending (Nife).

## In scope
- Profile: `PUT /v1/me/profile` (country + phone, validated for the country, stored as E.164),
  `GET /v1/me` extended with profile, KYC status and the next onboarding step.
- KYC: `POST /v1/kyc/sessions` (start or resume a Didit session, return the hosted URL),
  `GET /v1/kyc` (status + attempts), `POST /v1/kyc/refresh` (ask Didit for the authoritative result
  if a webhook was missed), `/webhooks/didit` stores and de-duplicates events and updates status.
- Didit adapter: real `start_kyc` and `get_status`; normalized session states; PRD statuses
  (Not started, In progress, Pending review, Action required, Approved, Rejected,
  Re-verification required); statuses never go backwards after a decision.
- `webhook_events` table (shared with stage 5): one row per provider event, unique per provider.
- Eligibility: one backend check for every restricted action (activate/execute rules, receive
  salary, beneficiary transfers, wallet → salary), `GET /v1/me/eligibility` explaining what is
  blocked and how to unlock it.
- Tiered limits: proposed amounts in one module, a pure check function for stages 5 and 7, shown in
  `GET /v1/me/eligibility`, decision logged.

## Out of scope
- Salary account provisioning (stage 5; it starts after KYC approval), beneficiaries and split
  rules (stage 4), the endpoints that actually move money (stages 5–7), verification-result
  emails/notifications (stage 11), admin user list with KYC status (stage 10), international KYC
  fields (Nigeria only at launch; the router rejects other countries).

## Acceptance criteria
- FR-02: `GET /v1/me` shows which onboarding steps are incomplete and the next step; completed steps
  are not repeated; restricted actions explain what to do to unlock them.
- FR-03: country and phone both required; phone validated for the selected country; saved on the profile.
- FR-04: Nigeria uses BVN or NIN (one is enough) + liveness through the provider; returning to an
  unfinished verification resumes it; pending review is shown as pending, never approved; Approved
  only when the provider's overall decision is Approved.
- FR-05: all seven PRD statuses supported and mapped consistently from provider statuses; the status
  reflects the provider's authoritative result (webhook or refresh); a status change updates
  eligibility; identity numbers are never stored or logged by PaySplit.
- FR-06: every restricted action is checked by the backend; a direct API call can't bypass it;
  KYC approval alone does not bypass limits.
- Scope/brief: tiered limits for unverified vs verified users.

## Definition of done
- All tests pass locally and in CI, including: forged/stale webhook signatures, duplicate webhooks
  (sequential and concurrent), out-of-order and late events, a decided status never reverting,
  unknown sessions, user A can't see user B's KYC, unauthenticated and admin tokens refused,
  pre-KYC restrictions enforced, limits enforced, rate limits.
- App started and every new endpoint called; a real Didit sandbox session created through the API,
  a result simulated with Didit's sandbox simulate endpoint, and the status picked up via refresh.
- Each acceptance criterion marked met / not met. Deployed check and real webhook delivery marked
  untested (deploy pending) with exact steps for Nife.
- docs/decisions.md, a KYC guide, OpenAPI descriptions and README updated; recap written.
