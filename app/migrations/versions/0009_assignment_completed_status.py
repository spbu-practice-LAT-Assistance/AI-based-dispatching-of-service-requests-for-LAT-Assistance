"""add completed to assignment_status

Revision ID: 0009_assignment_completed_status
Revises: 0008_execution_overdue_reason
"""
import sqlalchemy as sa
from alembic import op

revision = "0009_assignment_completed_status"
down_revision = "0008_execution_overdue_reason"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TYPE assignment_status ADD VALUE IF NOT EXISTS 'completed'")
    op.execute("ALTER TABLE assignments DROP CONSTRAINT IF EXISTS ck_assignments_pre_0009_status")


def downgrade() -> None:
    bind = op.get_bind()
    # Protect the check and install the historical status constraint in one transaction.
    bind.execute(sa.text("LOCK TABLE assignments IN ACCESS EXCLUSIVE MODE"))
    has_completed = bind.scalar(sa.text(
        "SELECT EXISTS (SELECT 1 FROM assignments WHERE status = 'completed')"
    ))
    if has_completed:
        raise RuntimeError("Cannot downgrade while assignments retain completed status")
    # Keep the enum label. Reject completed even from a writer queued during downgrade.
    op.create_check_constraint("ck_assignments_pre_0009_status", "assignments", "status::text <> 'completed'")
