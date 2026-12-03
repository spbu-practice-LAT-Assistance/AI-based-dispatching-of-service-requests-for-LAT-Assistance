"""Add the column comments already declared by the ORM."""

from alembic import op

revision = "0006_schema_metadata"
down_revision = "0005_module5_sla"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "assignment_attempts",
        "late_response_at",
        comment="Время просроченного ответа после тайм-аута (для аудита)",
    )
    op.alter_column(
        "recommendations",
        "candidates",
        comment="Упорядоченный список RankedCandidate (contractor_id, truck_id, rank, score, eta)",
    )
    op.alter_column(
        "sla_cases",
        "details",
        comment="Детализация случая от модуля 2",
    )


def downgrade() -> None:
    op.alter_column("sla_cases", "details", comment=None)
    op.alter_column("recommendations", "candidates", comment=None)
    op.alter_column("assignment_attempts", "late_response_at", comment=None)
