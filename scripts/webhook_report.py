"""Read-only report: were provider webhooks processed exactly once?

It answers three questions from the database:
1. Which webhook events did we record, and what did we do with each one?
2. For every Flutterwave payment we know about: how many salary payments, salary ledger
   transactions and split runs exist? (Each must be 0 or 1, never more.)
3. Does any table that must be unique per money movement contain duplicates? Is every
   ledger transaction balanced (debits = credits)?

Why it is safe to run against the real database:
- The whole session is READ ONLY (Postgres refuses any INSERT/UPDATE/DELETE).
- It prints ids, statuses and amounts only: no names, emails, account numbers or BVN/NIN.

Usage (from the repo root, with DATABASE_URL pointing at the database, e.g. in .env):

    python scripts/webhook_report.py
    python scripts/webhook_report.py --since 2026-12-09T19:00:00Z

Every delivery of a webhook is logged by the app as `webhook_received` (with its dedupe_key and
outcome), so the Render logs show how many times an event ARRIVED; this report shows how many
times it CHANGED anything.
"""

import argparse
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # allow `python scripts/webhook_report.py`

from sqlalchemy import text  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.session import get_sessionmaker  # noqa: E402


def print_table(title: str, rows: list, headers: list[str]) -> None:
    print(f"\n== {title} ({len(rows)} row{'s' if len(rows) != 1 else ''})")
    if not rows:
        print("   (none)")
        return
    cells = [[str(value) if value is not None else "-" for value in row] for row in rows]
    widths = [max(len(h), *(len(r[i]) for r in cells)) for i, h in enumerate(headers)]
    print("   " + "  ".join(h.ljust(w) for h, w in zip(headers, widths, strict=True)))
    for row in cells:
        print("   " + "  ".join(c.ljust(w) for c, w in zip(row, widths, strict=True)))


def report(db: Session, since: datetime | None) -> int:
    """Prints the report. Returns the number of problems found (0 = exactly-once holds)."""
    db.execute(text("SET TRANSACTION READ ONLY"))
    params = {"since": since or datetime(2000, 1, 1)}
    problems = 0

    events = db.execute(
        text(
            """
            SELECT received_at, provider, event_type, dedupe_key, outcome, target_type, target_id
            FROM webhook_events WHERE received_at >= :since ORDER BY received_at
            """
        ),
        params,
    ).all()
    print_table(
        "1. Webhook events recorded (one row per distinct event; repeat deliveries add no row)",
        [
            (
                r.received_at.isoformat(timespec="seconds"),
                r.provider,
                r.event_type,
                r.dedupe_key,
                r.outcome,
                f"{r.target_type}:{str(r.target_id)[:8]}" if r.target_id else None,
            )
            for r in events
        ],
        ["received_at (UTC)", "provider", "type", "dedupe_key", "outcome", "target"],
    )

    per_payment = db.execute(
        text(
            """
            SELECT sp.provider_transaction_id AS tx_id, sp.reference, sp.status, sp.confirmed_by, sp.amount_kobo,
                   (SELECT count(*) FROM salary_payments s2
                     WHERE s2.provider = sp.provider AND s2.provider_transaction_id = sp.provider_transaction_id)
                     AS payments,
                   (SELECT count(*) FROM ledger_transactions lt
                     WHERE lt.reference = 'salary:' || sp.provider || ':' || sp.provider_transaction_id)
                     AS salary_ledger_tx,
                   (SELECT count(*) FROM split_executions se WHERE se.salary_payment_id = sp.id) AS auto_splits,
                   (SELECT count(*) FROM webhook_events we
                     WHERE we.provider = sp.provider
                       AND we.dedupe_key LIKE 'charge.completed:' || sp.provider_transaction_id || ':%')
                     AS webhook_rows
            FROM salary_payments sp
            WHERE sp.provider_transaction_id IS NOT NULL
            ORDER BY sp.created_at
            """
        )
    ).all()
    print_table(
        "2. Per provider payment: every count must be 0 or 1",
        [
            (
                r.tx_id,
                (r.reference or "")[:14],
                r.status,
                r.confirmed_by,
                r.amount_kobo,
                r.payments,
                r.salary_ledger_tx,
                r.auto_splits,
                r.webhook_rows,
            )
            for r in per_payment
        ],
        [
            "provider_tx_id",
            "our_ref",
            "status",
            "confirmed_by",
            "amount_kobo",
            "payments",
            "ledger_tx",
            "auto_splits",
            "webhook_rows",
        ],
    )
    problems += sum(1 for r in per_payment if max(r.payments, r.salary_ledger_tx, r.auto_splits, r.webhook_rows) > 1)

    checks = {
        "salary payments sharing one provider transaction id": """
            SELECT provider || ':' || provider_transaction_id, count(*) FROM salary_payments
            WHERE provider_transaction_id IS NOT NULL GROUP BY provider, provider_transaction_id HAVING count(*) > 1""",
        "ledger transactions sharing one reference": """
            SELECT reference, count(*) FROM ledger_transactions GROUP BY reference HAVING count(*) > 1""",
        "split runs for the same salary payment": """
            SELECT salary_payment_id::text, count(*) FROM split_executions
            WHERE salary_payment_id IS NOT NULL GROUP BY salary_payment_id HAVING count(*) > 1""",
        "payouts for the same split allocation": """
            SELECT split_allocation_id::text, count(*) FROM payouts GROUP BY split_allocation_id HAVING count(*) > 1""",
        "webhook events recorded twice": """
            SELECT provider || ':' || dedupe_key, count(*) FROM webhook_events
            GROUP BY provider, dedupe_key HAVING count(*) > 1""",
        "unbalanced ledger transactions (debits != credits)": """
            SELECT transaction_id::text,
                   sum(CASE WHEN direction = 'debit' THEN amount_kobo ELSE -amount_kobo END)
            FROM ledger_entries GROUP BY transaction_id
            HAVING sum(CASE WHEN direction = 'debit' THEN amount_kobo ELSE -amount_kobo END) <> 0""",
    }
    print("\n== 3. Duplicate and balance checks (each must find 0)")
    for label, sql in checks.items():
        found = db.execute(text(sql)).all()
        problems += len(found)
        print(f"   {'OK  ' if not found else 'FAIL'} {len(found)} {label}")
        for row in found[:10]:
            print(f"        {row[0]}  x{row[1]}")

    totals = db.execute(
        text(
            """
            SELECT (SELECT count(*) FROM webhook_events WHERE provider = 'flutterwave') AS flw_events,
                   (SELECT count(*) FROM salary_payments WHERE status = 'confirmed') AS confirmed_payments,
                   (SELECT count(*) FROM split_executions) AS split_runs,
                   (SELECT count(*) FROM ledger_transactions) AS ledger_transactions
            """
        )
    ).one()
    print(
        f"\n== Totals: {totals.flw_events} Flutterwave webhook events, {totals.confirmed_payments} confirmed salary "
        f"payments, {totals.split_runs} split runs, {totals.ledger_transactions} ledger transactions"
    )
    print(f"\nRESULT: {'exactly-once holds (0 problems)' if problems == 0 else f'{problems} PROBLEM(S) FOUND'}")
    return problems


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--since", help="Only list webhook events received at/after this ISO time (UTC).")
    args = parser.parse_args()
    since = datetime.fromisoformat(args.since.replace("Z", "+00:00")) if args.since else None
    with get_sessionmaker()() as db:
        problems = report(db, since)
        db.rollback()  # nothing was written; end the read-only transaction cleanly
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
