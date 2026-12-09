import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, func
from sqlalchemy.dialects.postgresql import ENUM, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from database import Base


class SlaCaseState(str, enum.Enum):
    """Состояние SLA-случая."""
    OPEN = "open"                # контроль идёт
    VIOLATED = "violated"        # срок нарушен, ожидается эскалация
    ESCALATED = "escalated"      # передан на повторный подбор или оператору
    RESOLVED = "resolved"        # закрыт: заявка назначена без нарушения
    CLOSED = "closed"            # закрыт без нарушения по иным причинам


class SlaStage(str, enum.Enum):
    """Этап жизненного цикла, на котором отслеживается срок."""
    RESPONSE = "response"        # ожидание ответа исполнителя на предложение
    ASSIGNMENT = "assignment"    # ожидание назначения в пределах общего окна
    EXECUTION = "execution"      # контроль прибытия после назначения (событие AssignmentConfirmedEvent)


class SlaViolationReason(str, enum.Enum):
    """Причина эскалации по контракту с модулем 2 (SlaServiceProtocol)."""
    NO_ELIGIBLE_CONTRACTORS = "no_eligible_contractors"  # нет допустимых исполнителей
    NEEDS_CLARIFICATION = "needs_clarification"          # нехватка обязательных сведений
    NO_ROUTE = "no_route"                                # допустимый маршрут не найден
    PROVIDER_ERROR = "provider_error"                    # сбой провайдера маршрутизации
    CANDIDATES_EXHAUSTED = "candidates_exhausted"        # кандидаты исчерпаны
    SLA_WINDOW_EXPIRED = "sla_window_expired"            # истёк общий срок назначения
    EXECUTION_OVERDUE = "execution_overdue"              # просрочка исполнения после назначения


sla_case_state_type = ENUM(
    SlaCaseState,
    name="sla_case_state",
    metadata=Base.metadata,
    values_callable=lambda members: [member.value for member in members],
)
sla_stage_type = ENUM(
    SlaStage,
    name="sla_stage",
    metadata=Base.metadata,
    values_callable=lambda members: [member.value for member in members],
)
sla_violation_reason_type = ENUM(
    SlaViolationReason,
    name="sla_violation_reason",
    metadata=Base.metadata,
    values_callable=lambda members: [member.value for member in members],
)


class SlaCase(Base):
    """SLA-случай по плану реализации: срок, этап, причина отклонения и состояние случая.

    Дедлайн передаётся модулем 2 и хранится в базе, поэтому контроль
    восстанавливается после перезапуска приложения без таймеров в памяти.
    """

    __tablename__ = "sla_cases"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4,
        server_default=func.gen_random_uuid(),
    )
    request_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("service_requests.id", ondelete="CASCADE"),
        index=True,
    )

    # --- Состояние и этап ---
    state: Mapped[SlaCaseState] = mapped_column(
        sla_case_state_type, default=SlaCaseState.OPEN, server_default="open",
    )
    stage: Mapped[SlaStage] = mapped_column(sla_stage_type)

    # --- Срок: дедлайн текущего этапа (передаётся модулем 2) ---
    deadline: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    # --- Причина эскалации и её детализация ---
    violation_reason: Mapped[SlaViolationReason | None] = mapped_column(sla_violation_reason_type)
    details: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True), comment="Детализация случая от модуля 2",
    )

    # --- Временные метки ---
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(),
    )
    escalated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    def __repr__(self) -> str:
        return f"<SlaCase {self.id} request={self.request_id} [{self.state.value}/{self.stage.value}]>"
