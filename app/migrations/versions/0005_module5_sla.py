"""Модуль 5: SLA-случаи контроля сроков ответа и назначения.

Причины эскалации соответствуют контракту SlaServiceProtocol с модулем 2.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0005_module5_sla"
down_revision = "0004_module2_models"
branch_labels = None
depends_on = None


def upgrade():
    sla_case_state = postgresql.ENUM(
        "open", "violated", "escalated", "resolved", "closed",
        name="sla_case_state", create_type=False,
    )
    sla_stage = postgresql.ENUM(
        "response", "assignment", "execution",
        name="sla_stage", create_type=False,
    )
    sla_violation_reason = postgresql.ENUM(
        "no_eligible_contractors", "needs_clarification", "no_route",
        "provider_error", "candidates_exhausted", "sla_window_expired",
        name="sla_violation_reason", create_type=False,
    )
    sla_case_state.create(op.get_bind(), checkfirst=True)
    sla_stage.create(op.get_bind(), checkfirst=True)
    sla_violation_reason.create(op.get_bind(), checkfirst=True)

    op.create_table(
        "sla_cases",
        sa.Column("id", postgresql.UUID(), primary_key=True, server_default=sa.func.gen_random_uuid()),
        sa.Column("request_id", postgresql.UUID(), nullable=False),
        sa.Column("state", sla_case_state, nullable=False, server_default="open"),
        sa.Column("stage", sla_stage, nullable=False),
        sa.Column("deadline", sa.DateTime(timezone=True), nullable=False),
        sa.Column("violation_reason", sla_violation_reason),
        sa.Column("details", postgresql.JSONB(none_as_null=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("escalated_at", sa.DateTime(timezone=True)),
        sa.Column("closed_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(
            ["request_id"], ["service_requests.id"],
            name="fk_sla_cases_request_id_service_requests",
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_sla_cases_request_id", "sla_cases", ["request_id"])


def downgrade():
    raise RuntimeError(
        "Автоматический downgrade 0005_module5_sla запрещён: "
        "зафиксированные SLA-случаи и причины нарушений могут быть потеряны. "
        "Восстановите резервную копию до миграции в отдельной БД "
        "или подготовьте корректирующую ревизию с сохранением данных."
    )
