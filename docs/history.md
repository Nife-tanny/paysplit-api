# History, receipts, statements, dashboard, export (stage 9)

## Where the numbers come from
Every money movement is already one ledger transaction with a unique reference (stage 2). The
history **is** the ledger, seen from the user's side, with the latest transfer status joined in
from the payout records. So:
- nothing can be missing or shown twice (a duplicate webhook never made a second ledger row);
- statements always reconcile (opening + in − out = closing is computed and returned as `reconciles`);
- the dashboard agrees with the ledger, because it reads the ledger.

| Ledger kind | User sees | Flow | Status |
|---|---|---|---|
| salary_receipt | salary_received | in | successful |
| wallet_allocation | wallet_allocation | internal | successful |
| wallet_to_salary | wallet_to_salary | internal | successful |
| beneficiary_transfer | beneficiary_transfer | out | the transfer's: pending / retrying / successful / failed |
| reversal (of a transfer) | reversal | in | successful |
| transfer_settlement | hidden (PaySplit's own bookkeeping) | | |

"Internal" moves are never counted as income (FR-21). Pending/retrying transfers are never shown
as failed (FR-23) and never as sent: the dashboard shows them as `in_transit`.

## Endpoints
- `GET /v1/transactions` (filters `type`, `status`, `wallet_id`, `beneficiary_id`, `from`, `to`, `q`)
- `GET /v1/transactions/{id}`: links to split run, rule, salary payment, payout; provider reference; fees; reason + next step
- `GET /v1/transactions/{id}/receipt` and `/receipt.pdf`: successful transactions only (409 otherwise)
- `GET /v1/statements?from=&to=&wallet_id=&format=json|csv|pdf` (Lagos dates, inclusive, max 366 days)
- `GET /v1/dashboard`, `GET /v1/balances`
- `POST /v1/me/export` with `{"password": "..."}`

## Security notes
- Every query filters by the signed-in user: another user's transaction or wallet is a 404.
- Account numbers are masked in history, receipts and statements (`******0031`).
- CSV injection: text cells starting with `= + - @` get a leading apostrophe.
- Data export: password re-entry, 3 per hour, audited (`user.data_exported`), `Cache-Control: no-store`.
  Never includes the password hash, token hashes or BVN/NIN (never stored).
- PDF/CSV generation is rate limited (30/minute) because it costs CPU.

## Money in files
Amounts in CSV are naira with two decimals ("1500.00"), produced by integer division of kobo.
PDFs say "NGN 1,500.00" because the built-in PDF font has no naira sign.
