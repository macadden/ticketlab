"""store payment decisions

The gateway's decision is kept on the payment row, and payments and tickets get the date on which
a sweep looks for their lost work (ADR 0019).

Everything runs in one transaction: if an existing row breaks a check, nothing is applied. Tickets
still waiting for their PDF are due for their sweep at once.

The downgrade loses the refund reasons, the decision dates, the recovery dates and the attempts.
Pending tickets get a new recovery date if the database is upgraded again. With decided payments
that upgrade fails, applying nothing, at ck_payments_refunded_has_reason or
ck_payments_decision_is_complete. Their reason and date are gone and this revision does not invent
them. They cannot be written first either, because the columns do not exist before the upgrade: do
not downgrade a database with decided payments unless a backup can be restored.

Stop the app before a downgrade: it locks tickets before payments, the opposite of the app.

Revision ID: ffb7b4529a44
Revises: 1238b004c6b3
Create Date: 2026-12-30 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "ffb7b4529a44"
down_revision: str | Sequence[str] | None = "1238b004c6b3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("payments", sa.Column("recover_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "payments",
        sa.Column("recovery_attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column("payments", sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("payments", sa.Column("refund_reason", sa.String(length=32), nullable=True))
    op.add_column("tickets", sa.Column("recover_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "tickets",
        sa.Column("recovery_attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    op.execute("UPDATE tickets SET recover_at = now() WHERE status = 'PENDING_PDF'")
    op.create_check_constraint(
        op.f("ck_payments_refund_reason"),
        "payments",
        "refund_reason IN ('amount_mismatch', 'currency_mismatch', 'reservation_not_held',"
        " 'reservation_expired', 'limit_exceeded')",
    )
    op.create_check_constraint(
        op.f("ck_payments_refunded_has_reason"),
        "payments",
        "(status = 'REFUNDED') = (refund_reason IS NOT NULL)",
    )
    op.create_check_constraint(
        op.f("ck_payments_decision_is_complete"),
        "payments",
        "num_nulls(raw_payload, decided_at, payment_fingerprint) IN (0, 3)",
    )
    op.create_check_constraint(
        op.f("ck_payments_final_has_decision"),
        "payments",
        "status = 'PENDING' OR raw_payload IS NOT NULL",
    )
    op.create_check_constraint(
        op.f("ck_payments_unapplied_has_recover_at"),
        "payments",
        "status <> 'PENDING' OR raw_payload IS NULL OR recover_at IS NOT NULL",
    )
    op.create_check_constraint(
        op.f("ck_tickets_pending_has_recover_at"),
        "tickets",
        "status <> 'PENDING_PDF' OR recover_at IS NOT NULL",
    )
    op.create_index(
        "ix_payments_recover_at",
        "payments",
        ["recover_at"],
        unique=False,
        postgresql_where=sa.text("status = 'PENDING'"),
    )
    op.create_index(
        "ix_tickets_recover_at",
        "tickets",
        ["recover_at"],
        unique=False,
        postgresql_where=sa.text("status = 'PENDING_PDF'"),
    )


def downgrade() -> None:
    op.drop_index(
        "ix_tickets_recover_at",
        table_name="tickets",
        postgresql_where=sa.text("status = 'PENDING_PDF'"),
    )
    op.drop_index(
        "ix_payments_recover_at",
        table_name="payments",
        postgresql_where=sa.text("status = 'PENDING'"),
    )
    op.drop_constraint(op.f("ck_tickets_pending_has_recover_at"), "tickets", type_="check")
    op.drop_constraint(op.f("ck_payments_unapplied_has_recover_at"), "payments", type_="check")
    op.drop_constraint(op.f("ck_payments_final_has_decision"), "payments", type_="check")
    op.drop_constraint(op.f("ck_payments_decision_is_complete"), "payments", type_="check")
    op.drop_constraint(op.f("ck_payments_refunded_has_reason"), "payments", type_="check")
    op.drop_constraint(op.f("ck_payments_refund_reason"), "payments", type_="check")
    op.drop_column("tickets", "recovery_attempts")
    op.drop_column("tickets", "recover_at")
    op.drop_column("payments", "refund_reason")
    op.drop_column("payments", "decided_at")
    op.drop_column("payments", "recovery_attempts")
    op.drop_column("payments", "recover_at")
