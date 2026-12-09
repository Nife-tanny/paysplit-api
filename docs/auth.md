# Authentication guide (for client developers)

All endpoints are in the OpenAPI spec (`/docs`, `/openapi.json`). This page explains how they
fit together. Errors always look like `{"error": {"code", "message", "details", "request_id"}}`.

## Customer flow

```
POST /v1/auth/signup ─► email with link ─► GET /v1/auth/verify-email?token=… ─► POST /v1/auth/login
                                                                                    │
           access_token (15 min) + refresh_token ◄──────────────────────────────────┘
                 │
  Authorization: Bearer <access_token>  ──►  GET /v1/me, … (every protected endpoint)
                 │ 401 when it expires
                 ▼
  POST /v1/auth/refresh {refresh_token} ──► NEW access_token + NEW refresh_token (old one is now dead)
```

| Endpoint | What it does | Notable answers |
|---|---|---|
| `POST /v1/auth/signup` | Create account, send verification email | Always `202` with the same message (even for an existing email) |
| `GET/POST /v1/auth/verify-email` | Verify with the emailed token | `400 invalid_token` if wrong, used or expired (24 h) |
| `POST /v1/auth/resend-verification` | New verification email | Always `202`; max 3 per account per hour |
| `POST /v1/auth/login` | Sign in | `401 invalid_credentials`, `403 email_not_verified`, `429 account_locked` (5 wrong passwords → 15 min) |
| `POST /v1/auth/refresh` | Rotate tokens | `401 invalid_refresh_token`; re-using an old refresh token signs that session out |
| `POST /v1/auth/logout` | End this session | `204`; the access token stops working immediately |
| `GET /v1/auth/sessions` | List my signed-in devices | `current: true` marks this one |
| `DELETE /v1/auth/sessions/{id}` | Sign out one device | `404` for sessions that aren't mine |
| `POST /v1/auth/password/forgot` | Email a reset code (30 min) | Always `202` |
| `POST /v1/auth/password/reset` | New password with the code | Signs out every session |
| `POST /v1/auth/password/change` | New password while signed in (needs current password) | Signs out every OTHER session |
| `GET /v1/me` | My account | |

**Password rules**: 8–128 characters, at least one uppercase letter, one lowercase letter and one number.

**Rate limits** (per client IP): sign-up 10/hour, login 10/min, refresh 30/min, verify 20/min,
resend/forgot 5/hour, reset 10/min, change password 5 per 5 min. Over the limit: `429 rate_limited`
with a `Retry-After` header (seconds).

## Admin flow

Same shape under `/v1/admin/auth/*` (`login`, `refresh`, `logout`, `password/forgot`,
`password/reset`, `password/change`) and `GET /v1/admin/me`. Differences: there is no sign-up
(admins are created with `scripts/create_admin.py`), sessions last 12 hours, admin login is
limited to 5/min, and admin and customer tokens are not interchangeable (`403 forbidden`).

## curl walkthrough

```bash
BASE=http://localhost:8000   # or your Render URL

# 1. Sign up (use an inbox you can read)
curl -s -X POST $BASE/v1/auth/signup -H 'Content-Type: application/json' \
  -d '{"first_name":"Ada","last_name":"Obi","email":"you@example.com","password":"Correct1Horse","confirm_password":"Correct1Horse"}'

# 2. Open the link in the email (or POST the token)
curl -s -X POST $BASE/v1/auth/verify-email -H 'Content-Type: application/json' -d '{"token":"<token from the email>"}'

# 3. Sign in and keep the tokens
curl -s -X POST $BASE/v1/auth/login -H 'Content-Type: application/json' \
  -d '{"email":"you@example.com","password":"Correct1Horse"}'
ACCESS=<access_token>; REFRESH=<refresh_token>

# 4. Call a protected endpoint
curl -s $BASE/v1/me -H "Authorization: Bearer $ACCESS"

# 5. Refresh (save the NEW refresh token from the answer)
curl -s -X POST $BASE/v1/auth/refresh -H 'Content-Type: application/json' -d "{\"refresh_token\":\"$REFRESH\"}"

# 6. Sign out
curl -s -X POST $BASE/v1/auth/logout -H "Authorization: Bearer $ACCESS" -o /dev/null -w '%{http_code}\n'
```
