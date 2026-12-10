# Trying the API with curl (the main flow)

Every request below works against the live API. Set two shell variables first:

```bash
BASE=https://paysplit-api-m3xg.onrender.com   # or http://localhost:8000
EMAIL=you+try1@gmail.com                      # a new address you can read
```

Windows: use Git Bash, or Postman with [`postman/PaySplit.postman_collection.json`](postman/PaySplit.postman_collection.json)
(Import → set the collection variables `baseUrl`, `accessToken`, `adminToken`).

Money is always **integer kobo** (₦250,000 = `25000000`). Errors always look like
`{"error": {"code": "...", "message": "...", "details": ..., "request_id": "..."}}`.
Copy ids from one answer into the next request (shown as `<wallet id>` etc.).

## 1. Account

```bash
curl -s $BASE/health

curl -s -X POST $BASE/v1/auth/signup -H 'content-type: application/json' \
  -d '{"first_name":"Ada","last_name":"Obi","email":"'$EMAIL'","password":"Str0ng-Passw0rd!","confirm_password":"Str0ng-Passw0rd!"}'
# 202: always "check your email" (sign-up never reveals whether an email already has an account)

# Paste the verification code from the email (or the token= part of its link; copy it, don't open it):
curl -s -X POST $BASE/v1/auth/verify-email -H 'content-type: application/json' -d '{"token":"XXXX"}'

curl -s -X POST $BASE/v1/auth/login -H 'content-type: application/json' \
  -d '{"email":"'$EMAIL'","password":"Str0ng-Passw0rd!"}'
TOKEN=<access_token from the answer>          # lasts 15 minutes; POST /v1/auth/refresh for a new pair
AUTH="Authorization: Bearer $TOKEN"
```

## 2. Profile, then try to break the rules

```bash
curl -s -X PUT $BASE/v1/me/profile -H "$AUTH" -H 'content-type: application/json' \
  -d '{"country":"NG","phone":"08031234567"}'
curl -s $BASE/v1/me/eligibility -H "$AUTH"        # what is blocked before KYC, and the limits per tier
```

## 3. Wallets, beneficiary, draft rules (allowed before KYC)

```bash
curl -s -X POST $BASE/v1/wallets -H "$AUTH" -H 'content-type: application/json' -d '{"name":"Rent","category":"rent"}'
curl -s -X POST $BASE/v1/wallets -H "$AUTH" -H 'content-type: application/json' -d '{"name":"Car","category":"savings"}'
curl -s -X POST $BASE/v1/wallets -H "$AUTH" -H 'content-type: application/json' -d '{"name":"Emergency","category":"emergency"}'

# Look up the account holder's name first (Flutterwave's test account resolves to "Forrest Green")
curl -s -X POST $BASE/v1/beneficiaries/resolve-account -H "$AUTH" -H 'content-type: application/json' \
  -d '{"bank_code":"044","account_number":"0690000031"}'
curl -s -X POST $BASE/v1/beneficiaries -H "$AUTH" -H 'content-type: application/json' \
  -d '{"name":"Mum","category":"family","bank_code":"044","account_number":"0690000031"}'

# The PRD example: Rent fixed ₦100,000 (1), Mum 25% (2), Car fixed ₦120,000 (3), Emergency 10% (4)
curl -s -X POST $BASE/v1/split-rules -H "$AUTH" -H 'content-type: application/json' \
  -d '{"name":"To Rent","destination_type":"wallet","destination_id":"<Rent id>","allocation_type":"fixed","fixed_amount_kobo":10000000,"priority":1}'
curl -s -X POST $BASE/v1/split-rules -H "$AUTH" -H 'content-type: application/json' \
  -d '{"name":"To Mum","destination_type":"beneficiary","destination_id":"<Mum id>","allocation_type":"percentage","percentage_bps":2500,"priority":2}'
curl -s -X POST $BASE/v1/split-rules -H "$AUTH" -H 'content-type: application/json' \
  -d '{"name":"To Car","destination_type":"wallet","destination_id":"<Car id>","allocation_type":"fixed","fixed_amount_kobo":12000000,"priority":3}'
curl -s -X POST $BASE/v1/split-rules -H "$AUTH" -H 'content-type: application/json' \
  -d '{"name":"To Emergency","destination_type":"wallet","destination_id":"<Emergency id>","allocation_type":"percentage","percentage_bps":1000,"priority":4}'

# Activating before KYC is refused by the server: 403 kyc_required
curl -s -X POST $BASE/v1/split-rules/<rule id>/activate -H "$AUTH" -H 'content-type: application/json' -d '{"confirm":true}'
```

## 4. Identity verification (Didit sandbox)

```bash
curl -s -X POST $BASE/v1/kyc/sessions -H "$AUTH" -H 'content-type: application/json' -d '{"id_type":"nin"}'
# Open hosted_url to do it like a user, OR force the sandbox result (needs DIDIT_API_KEY in .env):
curl -s $BASE/v1/kyc -H "$AUTH"                   # current.provider_session_id
python scripts/kyc_simulate.py <provider_session_id> Approved
curl -s $BASE/v1/kyc -H "$AUTH"                   # kyc_status: approved (Didit's signed webhook arrived)
```

## 5. Salary account, rules on

```bash
curl -s -X POST $BASE/v1/salary-account -H "$AUTH"                  # Flutterwave static virtual account
for id in <rule ids>; do
  curl -s -X POST $BASE/v1/split-rules/$id/activate -H "$AUTH" -H 'content-type: application/json' -d '{"confirm":true}'
done
```

## 6. Salary arrives (admin test pay-in), the split runs once

```bash
curl -s -X POST $BASE/v1/admin/auth/login -H 'content-type: application/json' \
  -d '{"email":"<admin email>","password":"<admin password>"}'      # admins come only from scripts/create_admin.py
ADMIN="Authorization: Bearer <admin access_token>"
curl -s $BASE/v1/me -H "$AUTH"                                       # your user id

KEY=$(python -c "import uuid; print(uuid.uuid4())")
curl -s -X POST $BASE/v1/admin/salary-payins -H "$ADMIN" -H "Idempotency-Key: $KEY" -H 'content-type: application/json' \
  -d '{"user_id":"<user id>","amount_kobo":25000000}'
# Send the SAME command again: same pay-in id back, nothing new is charged.
# About 30 s later Flutterwave's webhook confirms it (or: POST /v1/admin/salary-payins/<id>/check)

curl -s $BASE/v1/salary-payments -H "$AUTH"      # confirmed, ₦250,000
curl -s $BASE/v1/splits -H "$AUTH"               # one automatic run
curl -s $BASE/v1/splits/<execution id> -H "$AUTH"
# Rent successful ₦100,000 · Mum pending ₦62,500 (transfer) · Car skipped (requested ₦120,000,
# available ₦87,500) · Emergency successful ₦25,000 · remaining ₦62,500 stays in the salary account
```

## 7. Run Now (preview first), history, statements

```bash
curl -s -X POST $BASE/v1/splits/run-now/preview -H "$AUTH"                     # nothing moves
KEY2=$(python -c "import uuid; print(uuid.uuid4())")                           # a NEW key per action
curl -s -X POST $BASE/v1/splits/run-now -H "$AUTH" -H "Idempotency-Key: $KEY2" -H 'content-type: application/json' \
  -d '{"preview_token":"<from the preview>","confirm":true}'

curl -s "$BASE/v1/transactions" -H "$AUTH"
curl -s "$BASE/v1/statements?from=2026-12-01&to=2026-12-31&format=csv" -H "$AUTH"
curl -s $BASE/v1/dashboard -H "$AUTH"
curl -s $BASE/v1/payouts -H "$AUTH"                                            # every transfer attempt
curl -s $BASE/v1/admin/ledger/integrity -H "$ADMIN"                            # debits = credits
```

## 8. Security checks you can try

```bash
curl -s $BASE/v1/wallets                                                        # 401: no token
curl -s $BASE/v1/wallets/<another user's wallet id> -H "$AUTH"                  # 404: never someone else's data
curl -s $BASE/v1/admin/users -H "$AUTH"                                         # 401/403: user token on an admin route
curl -s -X POST $BASE/webhooks/flutterwave -H 'verif-hash: guess' -d '{}'       # 401: forged webhook
for i in $(seq 1 12); do curl -s -o /dev/null -w "%{http_code} " -X POST $BASE/v1/auth/login \
  -H 'content-type: application/json' -d '{"email":"x@example.com","password":"wrong-password-1"}'; done   # ends in 429
```

The whole flow is automated (with checks) by `python scripts/smoke_test.py`.
