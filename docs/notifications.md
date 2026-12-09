# Notifications (stage 11)

Every important event creates one **notification**: it shows in the app (`GET /v1/notifications`)
and, unless the user turned that kind of email off, it is also **emailed** (Brevo).

## The events

| Kind | When | Category | Always emailed? |
|---|---|---|---|
| `new_login` | Sign-in from a browser/app + network not seen in the last 90 days | security | yes (mandatory) |
| `verification_result` | Verification approved, needs attention, rejected, in review, re-verify | verification | yes (mandatory) |
| `salary_received` | A confirmed pay-in is credited (admin test pay-ins say so) | salary | optional |
| `split_executed` | Every split run: each rule's result and what's left (full, partial, failed, transfers pending) | splits | optional |
| `insufficient_funds` | A fixed rule was skipped because there wasn't enough money (requested vs available) | splits | optional |
| `transfer_retrying` | A transfer failed once and will be retried (once per transfer, not per retry) | transfers | optional |
| `transfer_failed` | A transfer gave up; the money is back in the salary account | transfers | yes (mandatory) |
| `transfer_receipt` | A transfer to a beneficiary succeeded, with a link to the PDF receipt | receipts | optional |
| `upcoming_split` | Salary expected in 0–2 days and the split is ready (stage 8) | reminders | optional |
| `monthly_summary` | Last month's split summary, on the 1st (stage 8) | summaries | optional |

Welcome/verify-email, password reset and password-changed emails come from the auth flow (stage 1).

## How an email is sent (the outbox)

1. The code that changes money (or signs a user in) writes the notification **in the same
   database transaction**. If the change rolls back, so does the notification. It is written inside
   a SAVEPOINT: if the notification itself fails, only it is lost (and logged); the money change is kept.
2. The row is marked `email_status = pending` (or `skipped` if the user turned it off).
3. Right after the request or webhook is answered, a background task sends pending emails. The
   scheduler's `notification_emails` job (every tick) catches anything left over.
4. Sending: rows are claimed with `FOR UPDATE SKIP LOCKED` and marked `sending` with a 10-minute
   lease, so two workers never send the same email. A provider error → `pending` again, retried after
   1, 5, 15, 60 minutes; after 5 attempts → `failed`. A worker that crashed mid-send is taken over
   when its lease runs out.

`email_status` per notification: `pending`, `sending`, `sent`, `failed`, `skipped`.

## No duplicates
UNIQUE (user_id, dedupe_key): `salary:<payment id>`, `split:<execution id>`,
`payout:<id>:success|failed|retrying`, `kyc:<verification id>:<status>`, `new_login:<session id>`,
`upcoming_split:<date>`, `monthly_summary:<month>`. A duplicate webhook or a re-run job can't
notify (or email) twice.

## Preferences
`GET /v1/me/notification-preferences`, `PATCH` with e.g. `{"email": {"receipts": false}}`.
Switches: `salary`, `splits`, `transfers`, `receipts`, `reminders`, `summaries` (no row = all on).
`security` / `verification` → 422 `notification_mandatory`. Preferences only change emails: every
notification is still in the app, and money moves exactly the same way (FR-24).

## Privacy (FR-24)
Amounts, names the user chose ("Mum", "Rent"), bank name and the **last 4 digits** of an account.
Never BVN/NIN, full account numbers, or the provider's raw error text. The new-sign-in alert shows
the device (user agent) and a masked network address (`102.89.x.x`). Logs record the kind and the
outcome of each email, never the address or the content.
