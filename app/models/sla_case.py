import enum
import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, func
from sqlalchemy.dialects.postgresql import ENUM, UUID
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


class SlaViolationReason(str, enum.Enum):
    """Причина отклонения / нарушения SLA."""
    CONTRACTOR_REJECTED = "contractor_rejected"              # исполнитель отказал
    RESPONSE_TIMEOUT = "response_timeout"                    # тайм-аут ответа
    RESPONSE_OVERDUE = "response_overdue"                    # просроченный ответ
    NO_CANDIDATES = "no_candidates"                          # кандидаты исчерпаны
    ASSIGNMENT_WINDOW_EXPIRED = "assignment_window_expired"  # истёк общий срок назначения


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

    Дедлайн хранится в базе, поэтому контроль сроков восстанавливается
    после перезапуска приложения без отдельного хранения таймеров в памяти.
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

    # --- Срок: дедлайн текущего этапа ---
    deadline: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    # --- Причина отклонения (заполняется при нарушении и эскалации) ---
    violation_reason: Mapped[SlaViolationReason | None] = mapped_column(sla_violation_reason_type)

    # --- Временные метки ---
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(),
    )
    escalated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    def __repr__(self) -> str:
        return f"<SlaCase {self.id} request={self.request_id} [{self.state.value}/{self.stage.value}]>"
