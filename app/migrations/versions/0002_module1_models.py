"""Модели заказчика, заявки и истории статусов модуля 1."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0002_module1_models"
down_revision = "0001_service_requests"
branch_labels = None
depends_on = None


def upgrade():
    # PostgreSQL 16 разрешает ADD VALUE в транзакции. Новые значения
    # становятся доступны для записи после commit, поэтому здесь их не назначаем.
    op.execute("ALTER TYPE request_status ADD VALUE 'needs_clarification'")
    op.execute("ALTER TYPE request_status ADD VALUE 'processing_error'")
    status_type = postgresql.ENUM(name="request_status", create_type=False)

    op.create_table(
        "customers",
        sa.Column("id", postgresql.UUID(), primary_key=True, server_default=sa.func.gen_random_uuid()),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("external_identifiers", postgresql.JSONB(none_as_null=True)),
        sa.Column("communication_rules", postgresql.JSONB(none_as_null=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True)),
    )

    for column in (
        sa.Column("customer_id", postgresql.UUID()),
        sa.Column("service_type", sa.String()),
        sa.Column("vehicle_category", sa.String()),
        sa.Column("vehicle_vin", sa.String()),
        sa.Column("city", sa.String()),
        sa.Column("destination_address", sa.String(500)),
        sa.Column("destination_lat", sa.Float()),
        sa.Column("destination_lon", sa.Float()),
        sa.Column("execution_conditions", postgresql.JSONB(none_as_null=True)),
        sa.Column("equipment_requirements", postgresql.JSONB(none_as_null=True)),
        sa.Column("field_sources", postgresql.JSONB(none_as_null=True)),
        sa.Column("missing_fields", postgresql.JSONB(none_as_null=True)),
        sa.Column("conflicts", postgresql.JSONB(none_as_null=True)),
        sa.Column("processing_error", postgresql.JSONB(none_as_null=True)),
        sa.Column("revision", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("validated_revision", sa.Integer()),
        sa.Column("attempt_id", postgresql.UUID()),
        sa.Column("attempt_started_at", sa.DateTime(timezone=True)),
        sa.Column("attempt_expires_at", sa.DateTime(timezone=True)),
    ):
        op.add_column("service_requests", column)

    op.create_foreign_key(
        "fk_service_requests_customer_id_customers",
        "service_requests", "customers", ["customer_id"], ["id"], ondelete="SET NULL",
    )
    op.create_index("ix_service_requests_customer_id", "service_requests", ["customer_id"])
    for name in ("raw_text", "client_name", "client_phone"):
        op.alter_column("service_requests", name, nullable=True)

    op.create_table(
        "request_status_history",
        sa.Column("id", postgresql.UUID(), primary_key=True, server_default=sa.func.gen_random_uuid()),
        sa.Column("request_id", postgresql.UUID(), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("from_status", status_type),
        sa.Column("to_status", status_type, nullable=False),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("actor_type", sa.String(), nullable=False),
        sa.Column("actor_id", sa.String()),
        sa.Column("reason_code", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(
            ["request_id"], ["service_requests.id"],
            name="fk_request_status_history_request_id_service_requests",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("request_id", "sequence", name="uq_request_status_history_request_sequence"),
    )


def downgrade():
    raise RuntimeError(
        "Автоматический downgrade 0002_module1_models запрещён: "
        "новые данные, статусы и NULL в контактах или тексте могут быть потеряны. "
        "Восстановите резервную копию до миграции в отдельной БД "
        "или подготовьте корректирующую ревизию с сохранением данных."
    )
