# Stage 1 thread prompt: database + authentication

## Goal
Give PaySplit a real database (with migrations) and secure authentication for customers and
admins, so every later stage can rely on "who is calling" being proven and audited.

## Context
- Stage 0 (PR #1, branch `claude/project-thread-cu78u2`): FastAPI skeleton, settings with
  `SecretStr`, JSON logs with redaction, one error format, request IDs, provider ports,
  CI, `render.yaml`. This stage's branch is based on it.
- Source of truth: PRD v1.2 (FR-01, FR-02, FR-26, FR-29, FR-33, NFR 11.1), Scope (auth, rate
  limiting, audit log), Backend brief ("authentication (sign up, sign in, sessions, password
  reset), with every protected endpoint properly authorized").
- Env vars: DATABASE_URL, DATABASE_URL_POOLED, BREVO_API_KEY, BREVO_SENDER_EMAIL (never print
  them). Neon isn't reachable from the cloud dev box: use local Postgres for tests and runs.
- Nife is asleep and deploys Render in the morning: mark the deployed check as untested.

## In scope
- PostgreSQL via SQLAlchemy + Alembic; tables: users, admins, auth_sessions, one_time_tokens, audit_logs.
- Sign up (first/last name, email, password, confirm), email verification by link (Brevo),
  resend verification, sign in, JWT access token + rotating refresh token with revocable
  sessions, sign out, list/revoke sessions, forgot/reset password, change password, `GET /v1/me`.
- Rate limiting on auth endpoints, account lockout, per-account email caps.
- Append-only audit log for sensitive actions.
- Admin accounts in a separate table, created only via `scripts/create_admin.py`; admin
  login/refresh/logout/forgot/reset/change password, `GET /v1/admin/me`.
- CI with a Postgres service container; Render start command runs migrations.
- Confirm a real verification email is delivered by Brevo (Mailtrap fallback if not).

## Out of scope
- Profile (country, phone) and KYC: stage 3. Ledger and wallets: stage 2.
- Admin views of users/transactions (stage 10), admin profile editing (FR-33 name/phone; stage 10).
- New-login alert email and notification preferences (stage 11). MFA (optional, later).

## Acceptance criteria
- FR-01: required fields validated; email validated; password rules displayed (OpenAPI) and
  enforced; password = confirm; duplicate registration handled safely (no second account, no
  enumeration, even under concurrent requests); verification email sent; valid unexpired link
  verifies; invalid/expired/reused links don't; resend is rate-limited; no sign-in before verification.
- FR-02 (auth part): verified users can sign in and reach their account (`/v1/me`).
- FR-26: every protected endpoint requires a valid token; user A can't see or revoke user B's
  sessions; secrets and PII stay out of logs; sensitive operations audited.
- FR-29: admins sign in separately, can reset their password; customer accounts can't access
  admin endpoints; admin access logged; no public admin sign-up.
- FR-33 (password part): admin can change password; change is audited.
- NFR 11.1: passwords hashed (Argon2id); tokens stored hashed; audit log append-only.

## Definition of done
- All tests pass locally and in CI (show counts), including failure cases: wrong password,
  lockout, rate limits, expired/reused tokens, refresh-token reuse, concurrent sign-ups and
  refreshes, cross-user access, customer↔admin token separation, audit tamper attempts.
- App started and every new endpoint called (show requests and responses).
- Each acceptance criterion marked met / not met.
- Deployed check marked pending (Nife deploys in the morning).
- docs/decisions.md and OpenAPI descriptions updated; recap written.
