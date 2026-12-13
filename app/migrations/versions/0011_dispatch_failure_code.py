"""Preserve the latest relevant technical dispatch failure separately.

Revision ID: 0011_dispatch_failure_code
Revises: 0010_assignment_reservation
"""

import sqlalchemy as sa
from alembic import op

revision = "0011_dispatch_failure_code"
down_revision = "0010_assignment_reservation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("dispatch_operations", sa.Column("last_failure_code", sa.String(64), nullable=True))


def downgrade() -> None:
    op.drop_column("dispatch_operations", "last_failure_code")
