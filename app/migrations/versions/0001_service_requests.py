"""Базовая схема service_requests до расширения модуля 1."""
import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.dialects import postgresql

revision = "0001_service_requests"
down_revision = None
branch_labels = None
depends_on = None

status = sa.Enum(
    "new", "parsing", "parsed", "dispatching", "assigned", "in_progress",
    "completed", "cancelled", "escalated", name="request_status",
)
priority = sa.Enum("low", "medium", "high", "critical", name="priority")
channel = sa.Enum("phone", "email", "chat", "api", "web_form", name="source_channel")


def upgrade():
    if not context.is_offline_mode() and sa.inspect(op.get_bind()).has_table("service_requests"):
        raise RuntimeError(
            "Таблица service_requests уже существует. Сверьте схему с эталоном "
            "по docs/module1/infrastructure.md перед переходом на Alembic."
        )
    op.create_table(
        "service_requests",
        sa.Column("id", postgresql.UUID(), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("external_id", sa.String(255), unique=True, comment="ID из внешней системы"),
        sa.Column("status", status, nullable=False, server_default="new"),
        sa.Column("priority", priority, nullable=False, server_default="medium"),
        sa.Column("source_channel", channel, nullable=False),
        sa.Column("raw_text", sa.Text(), nullable=False, comment="Исходный текст обращения"),
        sa.Column("parsed_data", postgresql.JSONB(), comment="Структурированные поля после NLP"),
        sa.Column("ai_confidence_score", sa.Float(), comment="Уверенность NLP-модели (0-1)"),
        sa.Column("client_name", sa.String(255), nullable=False),
        sa.Column("client_phone", sa.String(20), nullable=False),
        sa.Column("vehicle_brand", sa.String(100)),
        sa.Column("vehicle_model", sa.String(100)),
        sa.Column("vehicle_year", sa.Integer()),
        sa.Column("vehicle_license_plate", sa.String(20)),
        sa.Column("issue_type", sa.String(50), comment="towing, flat_tire, battery, lockout, fuel, accident"),
        sa.Column("issue_description", sa.Text()),
        sa.Column("location_lat", sa.Float()),
        sa.Column("location_lon", sa.Float()),
        sa.Column("location_address", sa.String(500)),
        sa.Column("assigned_contractor_id", postgresql.UUID()),
        sa.Column("sla_deadline", sa.DateTime(timezone=True)),
        sa.Column("estimated_arrival_minutes", sa.Integer()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True)),
        sa.Column("resolved_at", sa.DateTime(timezone=True)),
        sa.Column("operator_notes", sa.Text()),
    )


def downgrade():
    op.drop_table("service_requests")
    for enum_type in (channel, priority, status):
        enum_type.drop(op.get_bind())
