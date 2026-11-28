"""Исполнители, история их заявок и сохранённый исторический рейтинг."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0003_contractor_rating"
down_revision = "0002_module1_models"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "contractors",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("latitude", sa.Float()),
        sa.Column("longitude", sa.Float()),
        sa.Column("empty_profile", postgresql.JSONB(none_as_null=True)),
        sa.Column("loaded_profile", postgresql.JSONB(none_as_null=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True)),
    )
    op.create_table(
        "contractor_orders",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.func.gen_random_uuid()),
        sa.Column("contractor_id", sa.String(length=64), sa.ForeignKey("contractors.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("order_id", sa.String(length=128), nullable=False),
        sa.Column("offered_at", sa.DateTime(timezone=True)),
        sa.Column("accepted_at", sa.DateTime(timezone=True)),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("response_minutes", sa.Float()),
        sa.Column("deadline_met", sa.Boolean()),
        sa.Column("successful", sa.Boolean()),
        sa.Column("cancelled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("excluded", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("cancellation_reason", sa.String(length=255)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("contractor_id", "order_id", name="uq_contractor_orders_contractor_order"),
    )
    op.create_index("ix_contractor_orders_contractor_id", "contractor_orders", ["contractor_id"])
    op.create_table(
        "contractor_ratings",
        sa.Column("contractor_id", sa.String(length=64), sa.ForeignKey("contractors.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("score", sa.Float(), nullable=False, server_default="50"),
        sa.Column("is_neutral", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("total_orders", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("evidence_orders", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("response_score", sa.Float()),
        sa.Column("deadline_score", sa.Float()),
        sa.Column("outcome_score", sa.Float()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("note", sa.String(length=500), nullable=False, server_default="Недостаточно данных"),
    )


def downgrade():
    op.drop_table("contractor_ratings")
    op.drop_index("ix_contractor_orders_contractor_id", table_name="contractor_orders")
    op.drop_table("contractor_orders")
    op.drop_table("contractors")
