# Thread prompt: webhook evidence + Flutterwave webhook hardening (between stages 11 and 12)

## Goal
Find out what the repeated `POST /webhooks/flutterwave` 200s on Render are (about every 10 minutes
since 19:39 UTC on Dec 9, after 404s between 19:16 and 19:36), prove each event changed money at
most once, and harden the handler: a valid signature with an unknown reference is answered 200 and
recorded as "unmatched"; only invalid signatures are rejected.

## Context
- `app/api/webhooks.py` (one route for all providers), `app/providers/flutterwave.py`
  (`verif-hash` check, `handle_webhook`, `verify_payin`), `app/services/payins.py` (credit once:
  advisory lock + UNIQUE provider transaction id + UNIQUE ledger reference), `app/services/payouts.py`
  (transfer webhooks), `app/services/webhook_events.py` + `webhook_events` table (UNIQUE provider + dedupe key).
- Neon is not reachable from cloud threads: evidence comes from the Flutterwave API (transaction
  list), GitHub Actions run history, Render logs (`webhook_received` lines) and a read-only report
  script Nife runs locally.

## In scope
- `scripts/webhook_report.py`: read-only exactly-once report (events, per-payment counts, duplicate checks, ledger balance).
- Signed events we can't act on -> 200 + one `webhook_events` row: unknown reference, transaction id
  unknown to Flutterwave, no id, unreadable body, unknown transfer reference, unknown event type.
- Repeat deliveries answered from our records before calling Flutterwave (an outage can't turn an
  already-processed event into a 503).
- Tests, decision log, OpenAPI description of `outcome`.

## Out of scope
- Database migration (outcome strings fit the existing column). Didit adapter changes.

## Acceptance criteria
- FR-07 / FR-18: duplicate payment notifications never create duplicate transactions or splits (retry storm test + report).
- Only a wrong `verif-hash` gets 401; every other signed delivery gets 200 except a first delivery
  during a provider outage (503, nothing recorded, so the retry is processed).
- Each distinct event is recorded once; repeats answer "duplicate".

## Definition of done
All tests pass (output shown), endpoints exercised, report script run against a database with data,
decision log updated, PR opened.
