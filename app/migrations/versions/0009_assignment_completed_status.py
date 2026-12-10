"""add completed to assignment_status

Revision ID: 0009_assignment_completed_status
Revises: 8de3351c2875
"""
from alembic import op

revision = "0009_assignment_completed_status"
down_revision = "8de3351c2875"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TYPE assignment_status ADD VALUE IF NOT EXISTS 'completed'")


def downgrade() -> None:
    # В PostgreSQL значения ENUM не удаляются без пересоздания типа
    pass