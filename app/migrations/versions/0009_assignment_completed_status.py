"""add completed to assignment_status

Revision ID: 0009_assignment_completed_status
Revises: 0008_execution_overdue_reason
"""
from alembic import op

revision = "0009_assignment_completed_status"
down_revision = "0008_execution_overdue_reason"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TYPE assignment_status ADD VALUE IF NOT EXISTS 'completed'")


def downgrade() -> None:
    # В PostgreSQL значения ENUM не удаляются без пересоздания типа
    pass