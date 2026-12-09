"""Причина нарушения просрочки исполнения (модуль 5)."""

import sqlalchemy as sa
from alembic import op


revision = "0008_execution_overdue_reason"
down_revision = "0007_dispatch_operations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        sa.text(
            "ALTER TYPE sla_violation_reason "
            "ADD VALUE IF NOT EXISTS 'execution_overdue'"
        )
    )


def downgrade() -> None:
    # PostgreSQL не поддерживает удаление значений типа ENUM.
    pass
