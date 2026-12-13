import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from database import Base


class DispatchOperationStatus(StrEnum):
    RUNNING = "running"
    PENDING = "pending"
    COMPLETED = "completed"
    FAILED = "failed"
    MANUAL_REVIEW = "manual_review"


class DispatchFailureCode(StrEnum):
    PREPARATION = "preparation_error"
    TEMPORARY_PREPARATION = "temporary_preparation_error"
    SEND_OFFER = "module5_send_offer_failed"
    NOTIFY_ASSIGNED = "module5_notify_assigned_failed"
    NOTIFY_ESCALATION = "module5_notify_escalation_failed"
    FINALIZE_PERSISTENCE = "dispatch_finalize_persistence_failed"
    FINALIZE_COMMIT = "dispatch_finalize_commit_failed"


class DispatchOperation(Base):
    """Операция передачи одной ревизии заявки в устойчивый каскад."""

    __tablename__ = "dispatch_operations"
    __table_args__ = (
        UniqueConstraint("request_id", "request_revision", name="uq_dispatch_operations_request_revision"),
        CheckConstraint(
            "attempt_count >= 0 AND (attempt_count = 0 OR request_revision > 0)",
            name="ck_dispatch_operations_counters",
        ),
        CheckConstraint(
            "(deadline_at IS NULL AND cascade_deadline_at IS NULL AND attempt_count = 0 "
            "AND status IN ('completed', 'manual_review')) OR "
            "(deadline_at IS NOT NULL AND cascade_deadline_at IS NOT NULL AND attempt_count > 0 "
            "AND deadline_at > created_at AND deadline_at <= cascade_deadline_at)",
            name="ck_dispatch_operations_deadlines",
        ),
        CheckConstraint(
            "(status = 'running' AND owner_token IS NOT NULL AND lease_expires_at IS NOT NULL "
            "AND lease_expires_at <= deadline_at AND next_attempt_at IS NULL AND completed_at IS NULL) OR "
            "(status = 'pending' AND owner_token IS NULL AND lease_expires_at IS NULL "
            "AND next_attempt_at IS NOT NULL AND next_attempt_at <= deadline_at AND completed_at IS NULL) OR "
            "(status IN ('completed', 'failed', 'manual_review') AND owner_token IS NULL "
            "AND lease_expires_at IS NULL AND next_attempt_at IS NULL AND completed_at IS NOT NULL)",
            name="ck_dispatch_operations_state",
        ),
        Index(
            "ix_dispatch_operations_recovery_due",
            text("coalesce(lease_expires_at, next_attempt_at)"),
            "id",
            postgresql_where=text("status IN ('running', 'pending')"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid())
    request_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("service_requests.id", ondelete="CASCADE"),
    )
    request_revision: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20))
    owner_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempt_count: Mapped[int] = mapped_column(Integer)
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cascade_deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error_code: Mapped[str | None] = mapped_column(String(64))
    last_failure_code: Mapped[str | None] = mapped_column(String(64))
