# Beneficiaries, split rules and the expected salary date (stage 4)

Plain-language guide to what stage 4 built and how to try it. FR numbers are from PRD v1.2.

## The three pieces

| Piece | What it is | Analogy |
|---|---|---|
| **Beneficiary** (FR-12, FR-13) | An external bank account the user pays (Mum, the landlord). | A saved contact in your banking app. |
| **Split rule** (FR-14 to FR-17) | "Send X of my salary to that wallet/beneficiary", with a priority. | A standing order that only fires when salary lands. |
| **Expected salary date** (FR-08) | The day of the month the user expects salary. Display only. | A calendar reminder: it never moves money. |

## Account-name lookup (Nife's design)

1. `POST /v1/beneficiaries/resolve-account` (or creating the beneficiary) checks the bank code against
   the payment provider's bank list (`GET /v1/banks`, cached 6 h, built-in fallback list if Flutterwave is down).
2. **Cache first**: table `resolved_account_names` holds every successful answer, one row per bank account.
   If anyone already looked this account up, no provider is called.
3. **Flutterwave, then Paystack** (`FallbackAccountNameResolver`). First name found wins.
4. Outcomes:
   - name found → stored in the cache, beneficiary `name_status: verified`;
   - Flutterwave (the primary) says "account doesn't exist" and Paystack doesn't find it either →
     `422 account_not_found`, nothing saved;
   - Flutterwave unavailable and Paystack unavailable or "not found" → beneficiary saved with
     `name_status: unverified` (not blocked). Only the primary's "not found" is final: Paystack's
     test mode answers "not found" for most real accounts, so it can't prove a number is wrong.
     `POST /v1/beneficiaries/{id}/verify-name` retries. A rule paying an unverified beneficiary can't be activated.
5. Abuse guard: lookup reveals names, so it is limited per IP (20/min) and per user (30/hour).

Settings: `ACCOUNT_LOOKUP_PROVIDER=flutterwave`, `ACCOUNT_LOOKUP_FALLBACK=paystack` (or `none`).

## Split rule life cycle

```
draft --activate {"confirm": true}--> active --pause--> paused --resume--> active
any state --DELETE--> archived (kept for history)
```

- **Drafts** need no KYC. **Activate/resume** need KYC approval (`403 kyc_required` otherwise).
- One rule per wallet and per beneficiary (`409 destination_has_rule` names the existing rule).
- Fixed: `fixed_amount_kobo` (₦50,000 = `5000000`). Percentage: `percentage_bps` (25% = `2500`), taken
  from the ORIGINAL confirmed salary and rounded down to the kobo (engine, stage 6).
- Priority 1 runs first, 10 last; ties go to the older rule. `GET /v1/split-rules` lists rules in that order.
- Active percentage rules can't add up to more than 100% (`409 percentage_total_exceeded`).
- Each rule shows `operational` and `blockers` (KYC not approved, beneficiary name unverified, destination deleted).
- A wallet or beneficiary with a rule can't be deleted until the rule is deleted. A beneficiary's bank
  account can't be changed while its rule is active (pause first).

## Try it (local or deployed)

```bash
TOKEN=...   # from POST /v1/auth/login
H="Authorization: Bearer $TOKEN"
curl -s -H "$H" $BASE/v1/banks | head -c 300
curl -s -H "$H" -H 'Content-Type: application/json' -X POST $BASE/v1/beneficiaries/resolve-account \
  -d '{"bank_code":"044","account_number":"0690000031"}'          # -> "Forrest Green"
curl -s -H "$H" -H 'Content-Type: application/json' -X POST $BASE/v1/beneficiaries \
  -d '{"name":"Mum","category":"family","bank_code":"044","account_number":"0690000031"}'
curl -s -H "$H" -H 'Content-Type: application/json' -X POST $BASE/v1/split-rules \
  -d '{"name":"Mum N50k","destination_type":"beneficiary","destination_id":"<beneficiary id>",
       "allocation_type":"fixed","fixed_amount_kobo":5000000,"priority":1}'
curl -s -H "$H" -H 'Content-Type: application/json' -X POST $BASE/v1/split-rules/<rule id>/activate -d '{"confirm":true}'
curl -s -H "$H" -H 'Content-Type: application/json' -X PUT $BASE/v1/me/salary-date -d '{"day_of_month":25}'
```

Demo account: Access Bank `044` / `0690000031` (Flutterwave test account, resolves to "Forrest Green").
