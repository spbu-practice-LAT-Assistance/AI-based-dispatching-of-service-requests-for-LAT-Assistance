"""Модели исполнителей, рекомендаций и назначений модуля 2."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0003_module2_models"
down_revision = "0002_module1_models"
branch_labels = None
depends_on = None


def upgrade():
    assignment_status_type = postgresql.ENUM(
        "searching",
        "assigned",
        "escalated",
        "cancelled",
        name="assignment_status",
        create_type=False,
    )
    attempt_status_type = postgresql.ENUM(
        "offered",
        "accepted",
        "rejected",
        "timeout",
        name="attempt_status",
        create_type=False,
    )

    bind = op.get_bind()
    assignment_status_type.create(bind, checkfirst=True)
    attempt_status_type.create(bind, checkfirst=True)

    op.create_table(
        "contractors",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.func.gen_random_uuid(),
        ),
        sa.Column("company_name", sa.String(255), nullable=False),
        sa.Column("contact_phone", sa.String(30), nullable=True),
        sa.Column(
            "service_types",
            postgresql.JSONB(none_as_null=True),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "service_area",
            postgresql.JSONB(none_as_null=True),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "vehicle_types",
            postgresql.JSONB(none_as_null=True),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("rating", sa.Float(), nullable=True),
        sa.Column("avg_response_minutes", sa.Integer(), nullable=True),
        sa.Column("active_requests_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("max_concurrent_requests", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("location_lat", sa.Float(), nullable=True),
        sa.Column("location_lon", sa.Float(), nullable=True),
        sa.Column("is_available", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_contractors_is_available", "contractors", ["is_available"])

    op.create_table(
        "recommendations",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.func.gen_random_uuid(),
        ),
        sa.Column("request_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("request_revision", sa.Integer(), nullable=False),
        sa.Column("rules_version", sa.String(64), nullable=False),
        sa.Column("candidates", postgresql.JSONB(none_as_null=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(
            ["request_id"],
            ["service_requests.id"],
            name="fk_recommendations_request_id_service_requests",
            ondelete="RESTRICT",
        ),
    )
    op.create_index("ix_recommendations_request_id", "recommendations", ["request_id"])

    op.create_table(
        "assignments",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.func.gen_random_uuid(),
        ),
        sa.Column("request_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("request_revision", sa.Integer(), nullable=False),
        sa.Column("recommendation_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "status",
            assignment_status_type,
            nullable=False,
            server_default="searching",
        ),
        sa.Column("assigned_contractor_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("assigned_truck_id", sa.String(100), nullable=True),
        sa.Column("current_attempt_order", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column(
            "window_started_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("window_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("escalation_reason", sa.String(100), nullable=True),
        sa.Column("escalation_details", postgresql.JSONB(none_as_null=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["request_id"],
            ["service_requests.id"],
            name="fk_assignments_request_id_service_requests",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["recommendation_id"],
            ["recommendations.id"],
            name="fk_assignments_recommendation_id_recommendations",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["assigned_contractor_id"],
            ["contractors.id"],
            name="fk_assignments_assigned_contractor_id_contractors",
            ondelete="SET NULL",
        ),
        sa.UniqueConstraint(
            "request_id",
            "request_revision",
            name="uq_assignments_request_revision",
        ),
    )
    op.create_index("ix_assignments_request_id", "assignments", ["request_id"])
    op.create_index("ix_assignments_status", "assignments", ["status"])
    op.create_index("ix_assignments_window_expires_at", "assignments", ["window_expires_at"])

    op.create_table(
        "assignment_attempts",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.func.gen_random_uuid(),
        ),
        sa.Column("assignment_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("contractor_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("truck_id", sa.String(100), nullable=True),
        sa.Column("attempt_order", sa.Integer(), nullable=False),
        sa.Column("rank", sa.Integer(), nullable=False),
        sa.Column("score", sa.Float(), nullable=True),
        sa.Column("eta_to_pickup_seconds", sa.Float(), nullable=True),
        sa.Column(
            "status",
            attempt_status_type,
            nullable=False,
            server_default="offered",
        ),
        sa.Column(
            "offered_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("responded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reason", sa.String(255), nullable=True),
        sa.Column("late_response_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["assignment_id"],
            ["assignments.id"],
            name="fk_assignment_attempts_assignment_id_assignments",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["contractor_id"],
            ["contractors.id"],
            name="fk_assignment_attempts_contractor_id_contractors",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "assignment_id",
            "attempt_order",
            name="uq_assignment_attempts_assignment_order",
        ),
    )
    op.create_index("ix_assignment_attempts_assignment_id", "assignment_attempts", ["assignment_id"])
    op.create_index("ix_assignment_attempts_contractor_id", "assignment_attempts", ["contractor_id"])
    op.create_index("ix_assignment_attempts_status", "assignment_attempts", ["status"])
    op.create_index("ix_assignment_attempts_expires_at", "assignment_attempts", ["expires_at"])


def downgrade():
    op.drop_index("ix_assignment_attempts_expires_at", table_name="assignment_attempts")
    op.drop_index("ix_assignment_attempts_status", table_name="assignment_attempts")
    op.drop_index("ix_assignment_attempts_contractor_id", table_name="assignment_attempts")
    op.drop_index("ix_assignment_attempts_assignment_id", table_name="assignment_attempts")
    op.drop_table("assignment_attempts")

    op.drop_index("ix_assignments_window_expires_at", table_name="assignments")
    op.drop_index("ix_assignments_status", table_name="assignments")
    op.drop_index("ix_assignments_request_id", table_name="assignments")
    op.drop_table("assignments")

    op.drop_index("ix_recommendations_request_id", table_name="recommendations")
    op.drop_table("recommendations")

    op.drop_index("ix_contractors_is_available", table_name="contractors")
    op.drop_table("contractors")

    bind = op.get_bind()
    postgresql.ENUM(name="attempt_status").drop(bind, checkfirst=True)
    postgresql.ENUM(name="assignment_status").drop(bind, checkfirst=True)