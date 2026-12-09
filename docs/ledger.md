# The ledger and wallets

PaySplit never stores a balance. It stores **movements**, and a balance is the sum of the
movements on an account. This page explains how, for reviewers and for frontend teams.

## Accounts

| Account | Owner | Kind | Grows with | Means |
|---|---|---|---|---|
| `provider_cash` | PaySplit (one per currency) | asset | debit | Money PaySplit holds at the payment provider |
| `payouts_in_transit` | PaySplit (one per currency) | liability | credit | Taken from a user for a bank transfer not yet confirmed |
| `user_salary` | one per user | liability | credit | The user's unallocated salary (their salary account) |
| `user_wallet` | one per wallet | liability | credit | Money set aside in that wallet |

At every moment: `provider_cash` = sum of all liabilities (what PaySplit holds = what it owes).
`GET /v1/admin/ledger/integrity` checks exactly this.

## Movements (transaction kinds)

Every movement is one transaction with a unique `reference` and at least two entries whose
debits equal its credits.

```
salary_receipt        provider_cash      DEBIT   ->  user_salary        CREDIT   (stage 5)
wallet_allocation     user_salary        DEBIT   ->  user_wallet        CREDIT   (stage 6)
wallet_to_salary      user_wallet        DEBIT   ->  user_salary        CREDIT   (FR-11, optional)
beneficiary_transfer  user_salary        DEBIT   ->  payouts_in_transit CREDIT   (stage 7, transfer sent)
transfer_settlement   payouts_in_transit DEBIT   ->  provider_cash      CREDIT   (stage 7, provider says success)
reversal              mirror image of an earlier transaction                     (e.g. provider says failed)
```

Example: ₦500,000 salary arrives, ₦100,000 goes to the Rent wallet.

| Transaction | Account | Debit | Credit |
|---|---|---|---|
| `salary:PAY123` (salary_receipt) | provider_cash | 50,000,000 | |
| | user_salary (Ada) | | 50,000,000 |
| `split:RUN1:RULE1` (wallet_allocation) | user_salary (Ada) | 10,000,000 | |
| | user_wallet (Ada / Rent) | | 10,000,000 |

Balances: provider_cash 50,000,000; Ada's salary 40,000,000; Rent 10,000,000. 40 + 10 = 50: nothing created or lost.

## Guarantees and who enforces them

| Guarantee | Python (`app/services/ledger.py`) | PostgreSQL (migration 0002) |
|---|---|---|
| Debits = credits, at least two lines | checked before insert | deferred trigger at COMMIT |
| Amounts are positive whole kobo | `int` only (no float, no bool) | `BIGINT`, `CHECK amount_kobo > 0` |
| One currency per entry/account | checked | composite foreign key `(account_id, currency)` |
| History never edited | no update code exists | trigger rejects UPDATE/DELETE |
| A movement is recorded once | same reference → existing transaction returned | `UNIQUE(reference)` |
| Reversed at most once | checked | `UNIQUE(reverses_transaction_id)` |
| No user balance below zero | row locks + check | (checked by the integrity report) |
| No posting to a deleted wallet | `closed_at` checked under lock | |

## Concurrency, in one paragraph

`post_transaction()` locks the involved account rows (`SELECT ... FOR UPDATE`, sorted by id)
before reading balances. A second request touching the same accounts waits until the first
commits, then sees the new balance. Sorting prevents deadlocks. `tests/test_ledger_concurrency.py`
fires parallel requests to prove it.

## Wallet endpoints

| Method | Path | Notes |
|---|---|---|
| GET | `/v1/wallets/categories` | savings, emergency, rent, bills, education, travel, investment, other |
| POST | `/v1/wallets` | `name`, `category`, optional `target_amount_kobo`, `description` → 201 |
| GET | `/v1/wallets?category=&include_deleted=&limit=&offset=` | paginated, oldest first |
| GET | `/v1/wallets/{id}` | balance, target progress, total allocated, total moved to salary, pending |
| PATCH | `/v1/wallets/{id}` | only fields sent; `"target_amount_kobo": null` removes the target |
| DELETE | `/v1/wallets/{id}` | 204, or `409 wallet_not_empty` while it holds money |
| GET | `/v1/wallets/{id}/activity` | ledger lines, newest first |

```bash
TOKEN=...   # from POST /v1/auth/login
curl -X POST localhost:8000/v1/wallets -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"name":"Rent","category":"rent","target_amount_kobo":120000000}'
curl localhost:8000/v1/wallets -H "Authorization: Bearer $TOKEN"
```
