"""index users by identity hash

Revision ID: 1238b004c6b3
Revises: 5f96508288fe
Create Date: 2026-12-28 19:30:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "1238b004c6b3"
down_revision: str | Sequence[str] | None = "5f96508288fe"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index("ix_users_identity_hash", "users", ["identity_hash"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_users_identity_hash", table_name="users")
