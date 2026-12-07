"""Устойчивые операции первичной диспетчеризации."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision = "0007_dispatch_operations"
down_revision = "0006_schema_metadata"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "dispatch_operations",
        sa.Column("id", postgresql.UUID(as_uuid=True), server_default=sa.func.gen_random_uuid(), nullable=False),
        sa.Column("request_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("request_revision", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("owner_token", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("deadline_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cascade_deadline_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_code", sa.String(64), nullable=True),
        sa.ForeignKeyConstraint(["request_id"], ["service_requests.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("request_id", "request_revision", name="uq_dispatch_operations_request_revision"),
        sa.CheckConstraint(
            "attempt_count >= 0 AND (attempt_count = 0 OR request_revision > 0)",
            name="ck_dispatch_operations_counters",
        ),
        sa.CheckConstraint(
            "(deadline_at IS NULL AND cascade_deadline_at IS NULL AND attempt_count = 0 "
            "AND status IN ('completed', 'manual_review')) OR "
            "(deadline_at IS NOT NULL AND cascade_deadline_at IS NOT NULL AND attempt_count > 0 "
            "AND deadline_at > created_at AND deadline_at <= cascade_deadline_at)",
            name="ck_dispatch_operations_deadlines",
        ),
        sa.CheckConstraint(
            "(status = 'running' AND owner_token IS NOT NULL AND lease_expires_at IS NOT NULL "
            "AND lease_expires_at <= deadline_at AND next_attempt_at IS NULL AND completed_at IS NULL) OR "
            "(status = 'pending' AND owner_token IS NULL AND lease_expires_at IS NULL "
            "AND next_attempt_at IS NOT NULL AND next_attempt_at <= deadline_at AND completed_at IS NULL) OR "
            "(status IN ('completed', 'failed', 'manual_review') AND owner_token IS NULL "
            "AND lease_expires_at IS NULL AND next_attempt_at IS NULL AND completed_at IS NOT NULL)",
            name="ck_dispatch_operations_state",
        ),
    )
    op.create_index(
        "ix_dispatch_operations_recovery_due", "dispatch_operations",
        [sa.text("coalesce(lease_expires_at, next_attempt_at)"), "id"],
        postgresql_where=sa.text("status IN ('running', 'pending')"),
    )


def downgrade() -> None:
    op.drop_table("dispatch_operations")
