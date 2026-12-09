# Admin views (stage 10)

Admins are created only with `scripts/create_admin.py` (no public sign-up) and sign in at
`POST /v1/admin/auth/login`. Customer tokens are refused on every `/v1/admin/*` endpoint (403).

| Need (PRD) | Endpoint |
|---|---|
| FR-30 platform numbers: total / verified / unverified users, total salary | `GET /v1/admin/dashboard` |
| FR-30 search and open users; who can receive a pay-in and why not | `GET /v1/admin/users?q=&kyc_status=&eligible_for_payin=` |
| FR-30/31 user detail: profile, verification, salary account, payments, wallets and beneficiaries with their rule and results, rules, runs | `GET /v1/admin/users/{id}` (audited `admin.user_viewed`) |
| FR-32 review before a pay-in (rules in run order, limit, what the split would do) | `GET /v1/admin/users/{id}/payin-preview?amount_kobo=` |
| FR-32 start and confirm a pay-in (stage 5) | `POST /v1/admin/salary-payins`, `POST /v1/admin/salary-payins/{id}/check` |
| FR-31 all salary transactions with filters; open one with its split | `GET /v1/admin/salary-transactions`, `GET /v1/admin/salary-transactions/{id}` |
| FR-32 history of admin-initiated runs | `GET /v1/admin/salary-transactions?source=admin_payin` |
| Split runs, transfers, scheduler, ledger check | `/v1/admin/splits`, `/v1/admin/payouts`, `/v1/admin/scheduler/*`, `/v1/admin/ledger/integrity` |
| FR-33 profile and password | `GET/PATCH /v1/admin/me`, `POST /v1/admin/auth/password/change`, `.../forgot`, `.../reset` |

## Privacy for admins
- Destination and salary account numbers are masked (`******0031`); phone numbers partly masked.
- BVN/NIN are never stored, so no admin can see them.
- Opening a user's details and editing the admin profile are written to the audit log (field
  names only, never values).

## Test vs live money
Admin pay-ins are sandbox test charges. They are counted separately (`test_payins_confirmed`)
from salary paid into salary accounts (`live_salary_confirmed`), and flagged `test_payin: true`
everywhere (FR-32: never represented as a live customer salary).
