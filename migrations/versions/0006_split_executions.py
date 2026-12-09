"""Stage 6: split executions and allocations (the split engine's history, FR-18 to FR-20).

Revision ID: 0006_split_executions
Revises: 0005_salary_accounts_payments
Create Date: 2026-12-09

Drafted with `alembic revision --autogenerate`, then reviewed by hand. Both tables are
history: every foreign key is RESTRICT, so nothing they point at can be hard-deleted.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0006_split_executions"
down_revision: str | Sequence[str] | None = "0005_salary_accounts_payments"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "split_executions",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("trigger", sa.String(length=10), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("salary_payment_id", sa.Uuid(), nullable=True),
        sa.Column("base_amount_kobo", sa.BigInteger(), nullable=False),
        sa.Column("available_kobo", sa.BigInteger(), nullable=False),
        sa.Column("allocated_to_wallets_kobo", sa.BigInteger(), nullable=False),
        sa.Column("allocated_to_beneficiaries_kobo", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(length=3), server_default="NGN", nullable=False),
        sa.Column("note", sa.String(length=60), nullable=True),
        sa.Column("idempotency_key", sa.String(length=100), nullable=True),
        sa.Column("request_fingerprint", sa.String(length=64), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "(trigger = 'automatic') = (salary_payment_id IS NOT NULL)",
            name=op.f("ck_split_executions_payment_matches_trigger"),
        ),
        sa.CheckConstraint("currency ~ '^[A-Z]{3}$'", name=op.f("ck_split_executions_currency_code")),
        sa.CheckConstraint(
            "status IN ('successful', 'partially_completed', 'failed', 'pending')",
            name=op.f("ck_split_executions_status_valid"),
        ),
        sa.CheckConstraint(
            "trigger <> 'run_now' OR idempotency_key IS NOT NULL", name=op.f("ck_split_executions_run_now_has_key")
        ),
        sa.CheckConstraint("trigger IN ('automatic', 'run_now')", name=op.f("ck_split_executions_trigger_valid")),
        sa.CheckConstraint(
            "allocated_to_wallets_kobo + allocated_to_beneficiaries_kobo <= available_kobo",
            name=op.f("ck_split_executions_allocations_within_available"),
        ),
        sa.CheckConstraint(
            "base_amount_kobo >= 0 AND available_kobo >= 0 AND allocated_to_wallets_kobo >= 0 "
            "AND allocated_to_beneficiaries_kobo >= 0",
            name=op.f("ck_split_executions_amounts_not_negative"),
        ),
        sa.ForeignKeyConstraint(
            ["salary_payment_id"],
            ["salary_payments.id"],
            name=op.f("fk_split_executions_salary_payment_id_salary_payments"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_split_executions_user_id_users"), ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_split_executions")),
        sa.UniqueConstraint("salary_payment_id", name=op.f("uq_split_executions_salary_payment_id")),
    )
    op.create_index("ix_split_executions_user_created", "split_executions", ["user_id", "created_at"], unique=False)
    op.create_index(
        "uq_split_executions_user_idempotency",
        "split_executions",
        ["user_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )
    op.create_table(
        "split_allocations",
        sa.Column("execution_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("split_rule_id", sa.Uuid(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("destination_type", sa.String(length=12), nullable=False),
        sa.Column("wallet_id", sa.Uuid(), nullable=True),
        sa.Column("beneficiary_id", sa.Uuid(), nullable=True),
        sa.Column("destination_name", sa.String(length=100), nullable=False),
        sa.Column("allocation_type", sa.String(length=10), nullable=False),
        sa.Column("fixed_amount_kobo", sa.BigInteger(), nullable=True),
        sa.Column("percentage_bps", sa.Integer(), nullable=True),
        sa.Column("priority", sa.Integer(), nullable=False),
        sa.Column("requested_kobo", sa.BigInteger(), nullable=False),
        sa.Column("allocated_kobo", sa.BigInteger(), nullable=False),
        sa.Column("available_before_kobo", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(length=12), nullable=False),
        sa.Column("skip_reason", sa.String(length=30), nullable=True),
        sa.Column("ledger_transaction_id", sa.Uuid(), nullable=True),
        sa.Column("payout_reference", sa.String(length=60), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "(status = 'skipped') = (skip_reason IS NOT NULL)", name=op.f("ck_split_allocations_skip_has_reason")
        ),
        sa.CheckConstraint(
            "(status IN ('skipped', 'failed') AND allocated_kobo = 0) "
            "OR (status IN ('successful', 'pending') AND allocated_kobo = requested_kobo "
            "AND ledger_transaction_id IS NOT NULL)",
            name=op.f("ck_split_allocations_executed_in_full"),
        ),
        sa.CheckConstraint(
            "allocation_type IN ('fixed', 'percentage')", name=op.f("ck_split_allocations_allocation_type_valid")
        ),
        sa.CheckConstraint(
            "destination_type IN ('wallet', 'beneficiary')", name=op.f("ck_split_allocations_destination_type_valid")
        ),
        sa.CheckConstraint(
            "skip_reason IS NULL OR skip_reason IN "
            "('insufficient_funds', 'amount_too_small', 'transfer_limit', 'destination_unavailable')",
            name=op.f("ck_split_allocations_skip_reason_valid"),
        ),
        sa.CheckConstraint(
            "status IN ('successful', 'pending', 'failed', 'skipped')", name=op.f("ck_split_allocations_status_valid")
        ),
        sa.CheckConstraint(
            "requested_kobo >= 0 AND allocated_kobo >= 0", name=op.f("ck_split_allocations_amounts_not_negative")
        ),
        sa.ForeignKeyConstraint(
            ["beneficiary_id"],
            ["beneficiaries.id"],
            name=op.f("fk_split_allocations_beneficiary_id_beneficiaries"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["execution_id"],
            ["split_executions.id"],
            name=op.f("fk_split_allocations_execution_id_split_executions"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["ledger_transaction_id"],
            ["ledger_transactions.id"],
            name=op.f("fk_split_allocations_ledger_transaction_id_ledger_transactions"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["split_rule_id"],
            ["split_rules.id"],
            name=op.f("fk_split_allocations_split_rule_id_split_rules"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_split_allocations_user_id_users"), ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["wallet_id"], ["wallets.id"], name=op.f("fk_split_allocations_wallet_id_wallets"), ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_split_allocations")),
        sa.UniqueConstraint("execution_id", "position", name="uq_split_allocations_execution_position"),
        sa.UniqueConstraint("execution_id", "split_rule_id", name="uq_split_allocations_execution_rule"),
        sa.UniqueConstraint("ledger_transaction_id", name=op.f("uq_split_allocations_ledger_transaction_id")),
        sa.UniqueConstraint("payout_reference", name=op.f("uq_split_allocations_payout_reference")),
    )
    op.create_index(op.f("ix_split_allocations_execution_id"), "split_allocations", ["execution_id"], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f("ix_split_allocations_execution_id"), table_name="split_allocations")
    op.drop_table("split_allocations")
    op.drop_index(
        "uq_split_executions_user_idempotency",
        table_name="split_executions",
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )
    op.drop_index("ix_split_executions_user_created", table_name="split_executions")
    op.drop_table("split_executions")
