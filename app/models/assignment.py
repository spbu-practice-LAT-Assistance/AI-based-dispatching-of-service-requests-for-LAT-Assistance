import enum
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ENUM, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from database import Base


class AssignmentStatus(str, enum.Enum):
    """Статусы процесса назначения исполнителя."""

    SEARCHING = "searching"
    ASSIGNED = "assigned"
    ESCALATED = "escalated"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class ReservationState(str, enum.Enum):
    UNKNOWN = "unknown"
    RESERVED = "reserved"
    RELEASED = "released"


class AttemptStatus(str, enum.Enum):
    """Статусы отдельной попытки предложения заявки исполнителю."""

    OFFERED = "offered"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    TIMEOUT = "timeout"


assignment_status_type = ENUM(
    AssignmentStatus,
    name="assignment_status",
    metadata=Base.metadata,
    values_callable=lambda members: [member.value for member in members],
)

attempt_status_type = ENUM(
    AttemptStatus,
    name="attempt_status",
    metadata=Base.metadata,
    values_callable=lambda members: [member.value for member in members],
)


class Recommendation(Base):
    """Сохранённый снимок ранжирования кандидатов от МС3."""

    __tablename__ = "recommendations"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=func.gen_random_uuid(),
    )
    request_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("service_requests.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    request_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    rules_version: Mapped[str] = mapped_column(String(64), nullable=False)
    candidates: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB(none_as_null=True),
        nullable=False,
        comment="Упорядоченный список RankedCandidate (contractor_id, truck_id, rank, score, eta, estimated_price)",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )

    def __repr__(self) -> str:
        return f"<Recommendation {self.id} req={self.request_id} rev={self.request_revision}>"


class Assignment(Base):
    """Процесс подбора и назначения по конкретной ревизии заявки."""

    __tablename__ = "assignments"
    __table_args__ = (
        UniqueConstraint(
            "request_id",
            "request_revision",
            name="uq_assignments_request_revision",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=func.gen_random_uuid(),
    )
    request_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("service_requests.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    request_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    recommendation_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("recommendations.id", ondelete="SET NULL"),
        nullable=True,
    )

    status: Mapped[AssignmentStatus] = mapped_column(
        assignment_status_type,
        nullable=False,
        default=AssignmentStatus.SEARCHING,
        server_default="searching",
        index=True,
    )
    assigned_contractor_id: Mapped[str | None] = mapped_column(
        String(64),
        ForeignKey("contractors.id", ondelete="SET NULL"),
        nullable=True,
    )
    reservation_state: Mapped[ReservationState] = mapped_column(
        Enum(
            ReservationState,
            name="ck_assignments_reservation_state",
            native_enum=False,
            create_constraint=True,
            length=8,
            values_callable=lambda members: [member.value for member in members],
        ),
        nullable=False,
        default=ReservationState.UNKNOWN,
        server_default=ReservationState.UNKNOWN.value,
    )
    assigned_truck_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    assigned_price: Mapped[Decimal | None] = mapped_column(
        Numeric(10, 2),
        nullable=True,
        comment="Итоговая согласованная стоимость услуги в рублях",
    )
    current_attempt_order: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0"),
    )

    # --- Общее SLA-окно 3–5 минут ---
    window_started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )
    window_expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True,
    )

    # --- Причина эскалации (если назначение не состоялось) ---
    escalation_reason: Mapped[str | None] = mapped_column(String(100), nullable=True)
    escalation_details: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True,
    )

    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), onupdate=func.now(), nullable=True,
    )

    recommendation: Mapped[Recommendation | None] = relationship()
    attempts: Mapped[list["AssignmentAttempt"]] = relationship(
        back_populates="assignment",
        order_by="AssignmentAttempt.attempt_order",
        cascade="all, delete-orphan",
    )

    def __repr__(self) -> str:
        return f"<Assignment {self.id} req={self.request_id} [{self.status.value}]>"


class AssignmentAttempt(Base):
    """Отдельная попытка предложить заявку кандидату из топа."""

    __tablename__ = "assignment_attempts"
    __table_args__ = (
        UniqueConstraint(
            "assignment_id",
            "attempt_order",
            name="uq_assignment_attempts_assignment_order",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=func.gen_random_uuid(),
    )
    assignment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("assignments.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    contractor_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("contractors.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    truck_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    attempt_order: Mapped[int] = mapped_column(Integer, nullable=False)
    rank: Mapped[int] = mapped_column(Integer, nullable=False)
    score: Mapped[float | None] = mapped_column(Float, nullable=True)
    eta_to_pickup_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    base_price: Mapped[Decimal | None] = mapped_column(
        Numeric(10, 2),
        nullable=True,
        comment="Базовая стоимость услуги на момент оффера (руб.)",
    )
    price_per_minute: Mapped[Decimal | None] = mapped_column(
        Numeric(10, 2),
        nullable=True,
        comment="Стоимость минуты пути на момент оффера (руб.)",
    )
    estimated_price: Mapped[Decimal | None] = mapped_column(
        Numeric(10, 2),
        nullable=True,
        comment="Итоговая расчётная стоимость услуги на момент оффера (руб.)",
    )

    status: Mapped[AttemptStatus] = mapped_column(
        attempt_status_type,
        nullable=False,
        default=AttemptStatus.OFFERED,
        server_default="offered",
        index=True,
    )
    offered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True,
    )
    responded_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    late_response_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="Время просроченного ответа после тайм-аута (для аудита)",
    )

    assignment: Mapped[Assignment] = relationship(back_populates="attempts")

    def __repr__(self) -> str:
        return (
            f"<AssignmentAttempt {self.id} order={self.attempt_order} "
            f"[{self.status.value}]>"
        )