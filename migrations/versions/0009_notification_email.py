"""Stage 11: email copies of notifications + notification preferences.

Revision ID: 0009_notification_email
Revises: 0008_scheduler_notifications
Create Date: 2026-12-09

- notifications gains a category, a mandatory flag and the email "outbox" columns
  (email_status pending/sending/sent/failed/skipped, attempts, next attempt, provider message id).
  Rows written by stage 8 are marked email "skipped": they were in-app only and must not be
  emailed now, days late.
- notification_preferences: one row per user with the optional email switches (no row = all on).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0009_notification_email"
down_revision: str | Sequence[str] | None = "0008_scheduler_notifications"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("notifications", sa.Column("category", sa.String(30), server_default="general", nullable=False))
    op.add_column("notifications", sa.Column("mandatory", sa.Boolean(), server_default="false", nullable=False))
    op.add_column("notifications", sa.Column("email_status", sa.String(10), server_default="skipped", nullable=False))
    op.add_column("notifications", sa.Column("email_attempts", sa.Integer(), server_default="0", nullable=False))
    op.add_column("notifications", sa.Column("email_next_attempt_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("notifications", sa.Column("email_sent_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("notifications", sa.Column("email_message_id", sa.String(100), nullable=True))
    op.add_column("notifications", sa.Column("email_error", sa.String(60), nullable=True))
    op.create_check_constraint(
        "ck_notifications_email_status",
        "notifications",
        "email_status IN ('pending', 'sending', 'sent', 'failed', 'skipped')",
    )
    op.create_index("ix_notifications_email_due", "notifications", ["email_status", "email_next_attempt_at"])
    op.create_table(
        "notification_preferences",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("email_salary", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("email_splits", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("email_transfers", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("email_receipts", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("email_reminders", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("email_summaries", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id"),
    )


def downgrade() -> None:
    op.drop_table("notification_preferences")
    op.drop_index("ix_notifications_email_due", table_name="notifications")
    op.drop_constraint("ck_notifications_email_status", "notifications", type_="check")
    for column in (
        "email_error",
        "email_message_id",
        "email_sent_at",
        "email_next_attempt_at",
        "email_attempts",
        "email_status",
        "mandatory",
        "category",
    ):
        op.drop_column("notifications", column)
