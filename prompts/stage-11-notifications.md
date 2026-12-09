# Stage 11 thread prompt: notifications (in-app + email, preferences)

## Goal
Tell users about every event that matters, in the app and by email, without duplicates, without
exposing sensitive data, respecting their email preferences, while mandatory security and service
notices always go out.

## Context
- Stage 8 created the `notifications` table (UNIQUE user + dedupe key), `notifications.notify()`,
  the in-app list endpoints and two notification sources (upcoming split, monthly summary).
- Brevo email adapter + `EmailSender` port exist (stage 1). Auth emails are sent in the background.
- Events live in: auth.sign_in, kyc.apply_result, payins.apply_payin, splits.run_automatic/run_now,
  payouts._finalize_success/_finalize_failed/_after_failed_attempt.
- Built on the stage 10 branch (PR 12).

## In scope
- Email copy of notifications through an outbox (status per notification, retries, lease).
- Events: new sign-in, verification result, salary received, split executed (full/partial),
  insufficient funds, transfer retrying, transfer failed, receipt per successful transfer
  (+ the stage 8 upcoming split and monthly summary).
- Preferences: GET/PATCH /v1/me/notification-preferences (optional emails only).
- Scheduler job `notification_emails`; background delivery after login, webhooks, Run Now, admin pay-in check.
- Tests, docs/notifications.md, decisions.md, recap.

## Out of scope
- Push and SMS (Scope: optional). Per-kind in-app switches (in-app is always kept). Email templates with images.

## Acceptance criteria
- FR-24: preferences section; transactional emails for verification result, salary received,
  receipt per disbursement, failed transfer, monthly summary; mandatory notices distinguished and
  always sent; no duplicates for the same event; no sensitive identity/account data; preferences
  don't change financial transactions.
- Scope §6: in-app + email on verification approved/rejected, split executed (full or partial),
  transfer failed or retrying, insufficient funds, upcoming split, new-login/security alerts.
- FR-26: users can only see and mark their own notifications; preference changes audited.

## Definition of done
- Tests incl. duplicate webhooks (sequential and concurrent), email provider failures and retries,
  two workers at once, crashed worker, disabled account, notification failure not blocking money,
  other users' notifications 404, mandatory categories can't be turned off.
- Full suite green, ruff clean, migration upgrades and downgrades.
- App run locally: preferences, new-device alert, salary → split → notifications, tick sends/retries.
- docs + decision log + recap with the five parts.
