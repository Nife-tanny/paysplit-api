# Profile, identity verification (KYC) and limits

Stage 3. PRD FR-02 to FR-06, Scope §3 and Appendix B.

## The flow in one picture

```
sign up -> verify email -> PUT /v1/me/profile -> POST /v1/kyc/sessions -> user opens hosted_url
                           (country + phone)     (Didit session)          (BVN or NIN + selfie on Didit)
                                                                                    |
            GET /v1/me, GET /v1/kyc  <- user status updated <- POST /webhooks/didit (signed)
                                                            <- or POST /v1/kyc/refresh (asks Didit)
```

PaySplit never receives the BVN/NIN number or the selfie: the user types them on Didit's page.
We store only the session id, its status, and which identifier TYPE the user said they'd use.

## Statuses

Three layers, from the provider's words to what the user sees:

| Didit says | Session state (`state`) | Scope status (`check_status`) | User status (FR-05) |
|---|---|---|---|
| Not Started, In Progress | open | pending | in_progress |
| Awaiting User, Resubmitted | needs_user_action | pending | action_required |
| In Review | in_review | in_review | pending_review |
| Approved | approved | approved | **approved** |
| Declined, because the BVN/NIN lookup failed | lookup_failed | rejected | action_required (fix and retry) |
| Declined, because liveness / face match failed, or no detail | rejected | rejected | rejected |
| Abandoned, Expired | closed | pending | action_required (start again) |
| Kyc Expired | approval_expired | pending | reverification_required |
| (no session yet) | | | not_started |

**Why a Declined can mean two things**: in a Simple Didit workflow, every lookup failure is locked to
"Declined". The adapter reads the decision's per-step results to tell them apart:

| Decision detail | `decline_reason` | User status | Message (from `GET /v1/kyc` → `reason_message`) |
|---|---|---|---|
| lookup `no_match`, number not in the register (or `format_rejected`) | `id_not_found` | action_required | We couldn't find a record for that BVN/NIN: check the number |
| lookup `partial_match`, or `no_match` where the number matched | `details_mismatch` | action_required | Name or date of birth doesn't match the record |
| lookup `provider_error` | `provider_unavailable` | action_required | Register unreachable, not your fault, try later (doesn't use an attempt) |
| a liveness check `Declined` | `liveness_failed` | rejected | Selfie check didn't pass |
| a face match `Declined` | `face_mismatch` | rejected | Selfie didn't match the record |
| none of the above | `other` | rejected | Declined; try again or contact support |

Both action_required and rejected users can start a new session (until the attempt cap). Only the
reason codes are read: the decision's comparison rows also contain the number the user typed, and
we never copy them.

Only `approved` unlocks money actions. Pending review is never treated as approved.
Unknown Didit words are ignored, never guessed (Didit's statuses are case-sensitive).

## Rules that keep the status right

1. **One event, one effect.** Every webhook is stored in `webhook_events` with a unique
   `(provider, event_id)`. A retry or a duplicate answers `200 {"outcome": "duplicate"}` and
   changes nothing, even when 5 copies arrive at the same moment (the database's unique
   constraint decides which one wins).
2. **Late events lose.** Each Didit event carries `created_at` (when the status changed). An event
   older than the last change we applied is ignored (`ignored_stale`).
3. **Decisions are final against progress.** After Approved or Declined, a late "In Progress"
   (even with a newer timestamp) is ignored (`ignored_final`). Only a newer decision (a reviewer
   overturning it) or "Kyc Expired" can change it, and every change is in the audit log.
4. **The newest attempt decides.** A user's status is the status of their most recent session.
5. **No database lock is held while calling Didit.** We read, release, call Didit, then lock
   and write. Two parallel "start" calls still record one session: Didit returns the same
   unfinished session for the same user, and `(provider, provider_session_id)` is unique.
6. **Attempts are capped** (`KYC_MAX_ATTEMPTS`, default 5): each live BVN/NIN lookup costs money.

## Endpoints

| Endpoint | What it does |
|---|---|
| `GET /v1/countries` | Supported countries (Nigeria) with accepted ID types |
| `PUT /v1/me/profile` | Country + phone. Errors: `invalid_phone`, `country_not_supported` (422), `country_locked` (409) |
| `GET /v1/me` | Account + profile + `kyc_status` + onboarding steps and next step |
| `GET /v1/me/eligibility` | Every restricted action, allowed or not, why, the next step, and your limits |
| `POST /v1/kyc/sessions` | Start (or resume) verification; returns `hosted_url` |
| `GET /v1/kyc` | Status, next step, attempts, current session, history |
| `POST /v1/kyc/refresh` | Ask Didit for the current result (if a webhook was missed) |
| `GET /v1/kyc/return` | Where Didit sends the browser afterwards (ignores the query string) |
| `POST /webhooks/didit` | Didit's signed result |

## Try it (curl)

```bash
BASE=http://localhost:8000          # or your Render URL
TOKEN=...                           # access_token from POST /v1/auth/login
H="Authorization: Bearer $TOKEN"

curl -s -X PUT $BASE/v1/me/profile -H "$H" -H 'content-type: application/json' \
  -d '{"country":"NG","phone":"0803 123 4567"}'
curl -s -X POST $BASE/v1/kyc/sessions -H "$H" -H 'content-type: application/json' -d '{"id_type":"nin"}'
curl -s $BASE/v1/kyc -H "$H"                 # note current.provider_session_id
curl -s $BASE/v1/me/eligibility -H "$H"
```

To finish a sandbox verification:
- **In the browser**: open `hosted_url`. Didit's sandbox page shows a scenario picker before the
  camera step; choose an outcome (e.g. approve). No real BVN/NIN or face is needed.
- **From the terminal** (no browser): `python scripts/kyc_simulate.py <provider_session_id> Approved`.
  Didit then sends the real signed webhook to the URL configured in its console. Add
  `--no-webhook` and call `POST /v1/kyc/refresh` instead if webhooks aren't set up yet.

## Restricted actions (FR-06)

`app/services/eligibility.py` lists them: activate split rules, run splits, receive salary (and
get a salary account), beneficiary transfers, wallet → salary moves. Stages 4–7 protect each
endpoint with `Depends(require_eligible(RestrictedAction.X))`. Before approval the answer is:

```json
{"error": {"code": "kyc_required", "message": "Identity verification is required for this action (your status: In progress).",
           "details": {"action": "run_split", "kyc_status": "in_progress", "next_step": "Finish verification on the link ..."}}}
```

Wallets, beneficiaries and draft rules stay available before approval (they're configuration).

## Tiered limits (approved Dec 9)

| Tier | Each beneficiary transfer | Beneficiary transfers per day | One salary pay-in |
|---|---|---|---|
| 0 Unverified | ₦0 | ₦0 | ₦0 |
| 1 Verified (BVN or NIN + liveness) | ₦1,000,000 | ₦5,000,000 | ₦20,000,000 |

Days reset at midnight Lagos time. Wallet allocations are internal and have no limit. Stage 7 calls
`limits.check_transfer(user, amount_kobo, sent_today_kobo)`; stage 5 calls
`limits.payin_within_limit` and holds an over-limit pay-in for review instead of splitting it.
Reasoning and the CBN comparison: `docs/decisions.md`.

## Setting up Didit webhooks (Nife, after the Render deploy)

1. Didit Business Console → your **sandbox** application → **Webhooks** → add a destination:
   URL `https://<your-render-url>/webhooks/didit`, version **v3**, events `status.updated` and
   `data.updated`.
2. Copy the destination's **secret shared key**. In Render → your service → **Environment**, set
   `DIDIT_WEBHOOK_SECRET` to it (never paste it in chat or commit it). Save; Render redeploys.
3. Test: start a session through the API, then `python scripts/kyc_simulate.py <provider_session_id> Approved`
   from your laptop (with `DIDIT_API_KEY` in your `.env`). Within a few seconds `GET /v1/kyc`
   should show `approved`, and Render's log shows `webhook_received ... outcome: applied`.
   Didit's console also has a "Try webhook" button. Its test event is not a session event, so we
   answer `200` with `outcome: ignored_type`: that still proves delivery and the signature work.
