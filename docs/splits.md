# Splits: how salary is divided (stage 6)

## When a split runs
- **Automatically**, once, when a salary payment is **confirmed** (Flutterwave's verify API said it succeeded and the ledger recorded it). Never on the expected salary date.
- **Run Now**, when you ask: it only uses unallocated money in your salary account.

## How the rules are applied (FR-19)
1. Only **active** rules, in priority order (1 first). Same priority: the rule created first goes first.
2. Each rule asks for an amount: a fixed amount, or a percentage of the **original salary**, rounded **down** to the kobo.
3. If the amount fits in what is left, it is moved in full. If not, the rule is **skipped** ("Skipped — Insufficient Funds") and both the requested and the available amounts are recorded. A rule is never partly paid.
4. The next rule is checked against what is left.
5. Whatever is left stays in your salary account.

Example: salary ₦250,000; rules Rent ₦100,000 (1), Mum 25% (2), Car ₦120,000 (3), Emergency 10% (4):

| Rule | Requested | Available at its turn | Result |
|---|---|---|---|
| Rent | ₦100,000 | ₦250,000 | Successful |
| Mum (beneficiary) | ₦62,500 | ₦150,000 | Pending (transfer awaiting confirmation) |
| Car | ₦120,000 | ₦87,500 | Skipped — Insufficient Funds |
| Emergency | ₦25,000 | ₦87,500 | Successful |

₦62,500 stays in the salary account. Overall status: **Pending** until Mum's transfer is confirmed (stage 7), then Partially Completed (Car was skipped).

## Endpoints
| What | Endpoint |
|---|---|
| Split history | `GET /v1/splits` (filters: `trigger`, `status`) |
| One run with its breakdown | `GET /v1/splits/{id}` |
| Run Now: preview | `POST /v1/splits/run-now/preview` |
| Run Now: confirm | `POST /v1/splits/run-now` with `{"preview_token": "...", "confirm": true}` and an `Idempotency-Key` header |
| Move to Salary Account (FR-11) | `POST /v1/wallets/{id}/move-to-salary/preview`, then `POST /v1/wallets/{id}/move-to-salary` with an `Idempotency-Key` |
| Admin: runs (e.g. the split an admin pay-in produced) | `GET /v1/admin/splits?salary_payment_id=...`, `GET /v1/admin/splits/{id}` |

## Safety
- One automatic split per salary payment (database unique constraint), however many times Flutterwave sends the webhook.
- A run is one database transaction: all of it is recorded, or none.
- Runs for the same user queue up behind a lock on the user's row.
- Beneficiary money is set aside in the ledger (`payouts_in_transit`) at split time, so no later rule can use it again.
