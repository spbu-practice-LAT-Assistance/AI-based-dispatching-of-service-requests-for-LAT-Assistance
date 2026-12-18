import enum
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import BigInteger, DateTime, Enum, Float, ForeignKey, Integer, String, Text, func, text
from sqlalchemy.dialects.postgresql import ENUM, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from database import Base

if TYPE_CHECKING:
    from models.customer import Customer
    from models.request_history import RequestStatusHistory


class RequestStatus(str, enum.Enum):
    """Статусы жизненного цикла заявки."""
    NEW = "new"
    PARSING = "parsing"
    PARSED = "parsed"
    DISPATCHING = "dispatching"
    ASSIGNED = "assigned"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    ESCALATED = "escalated"
    NEEDS_CLARIFICATION = "needs_clarification"
    PROCESSING_ERROR = "processing_error"


request_status_type = ENUM(
    RequestStatus,
    name="request_status",
    metadata=Base.metadata,
    values_callable=lambda members: [member.value for member in members],
)


class Priority(str, enum.Enum):
    """Приоритет заявки."""
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class SourceChannel(str, enum.Enum):
    """Канал поступления заявки."""
    PHONE = "phone"
    EMAIL = "email"
    CHAT = "chat"
    API = "api"
    WEB_FORM = "web_form"


class ServiceRequest(Base):
    """Модель сервисной заявки на техпомощь."""

    __tablename__ = "service_requests"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4,
        server_default=func.gen_random_uuid(),
    )
    external_id: Mapped[str | None] = mapped_column(
        String(255), unique=True, nullable=True, comment="ID из внешней системы",
    )

    # --- Статус и приоритет ---
    status: Mapped[RequestStatus] = mapped_column(
        request_status_type,
        default=RequestStatus.NEW, server_default="new",
    )
    priority: Mapped[Priority] = mapped_column(
        Enum(Priority, name="priority", create_constraint=True, values_callable=lambda x: [e.value for e in x]),
        default=Priority.MEDIUM, server_default="medium",
    )
    source_channel: Mapped[SourceChannel] = mapped_column(
        Enum(SourceChannel, name="source_channel", create_constraint=True, values_callable=lambda x: [e.value for e in x]),
    )

    # --- Текст заявки и NLP ---
    raw_text: Mapped[str | None] = mapped_column(Text, comment="Исходный текст обращения")
    parsed_data: Mapped[dict | None] = mapped_column(
        JSONB, nullable=True, comment="Структурированные поля после NLP",
    )
    ai_confidence_score: Mapped[float | None] = mapped_column(
        Float, nullable=True, comment="Уверенность NLP-модели (0-1)",
    )

    # --- Заказчик и контактное лицо ---
    customer_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("customers.id", ondelete="SET NULL"), index=True,
    )
    customer: Mapped["Customer | None"] = relationship(back_populates="requests")
    client_name: Mapped[str | None] = mapped_column(String(255))
    client_phone: Mapped[str | None] = mapped_column(String(20))
    telegram_chat_id: Mapped[int | None] = mapped_column(BigInteger)

    # --- Транспортное средство ---
    vehicle_category: Mapped[str | None] = mapped_column(String())
    vehicle_brand: Mapped[str | None] = mapped_column(String(100), nullable=True)
    vehicle_model: Mapped[str | None] = mapped_column(String(100), nullable=True)
    vehicle_year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    vehicle_license_plate: Mapped[str | None] = mapped_column(String(20), nullable=True)
    vehicle_vin: Mapped[str | None] = mapped_column(String())

    # --- Услуга и причина обращения ---
    service_type: Mapped[str | None] = mapped_column(String())
    issue_type: Mapped[str | None] = mapped_column(
        String(50), nullable=True,
        comment="towing, flat_tire, battery, lockout, fuel, accident",
    )
    issue_description: Mapped[str | None] = mapped_column(Text, nullable=True)

    # --- Геолокация ---
    city: Mapped[str | None] = mapped_column(String())
    location_lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    location_lon: Mapped[float | None] = mapped_column(Float, nullable=True)
    location_address: Mapped[str | None] = mapped_column(String(500), nullable=True)
    destination_address: Mapped[str | None] = mapped_column(String(500))
    destination_lat: Mapped[float | None] = mapped_column(Float)
    destination_lon: Mapped[float | None] = mapped_column(Float)

    # --- Условия исполнения и результат проверки ---
    execution_conditions: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    equipment_requirements: Mapped[list[str] | None] = mapped_column(JSONB(none_as_null=True))
    field_sources: Mapped[dict[str, dict[str, Any]] | None] = mapped_column(JSONB(none_as_null=True))
    missing_fields: Mapped[list[str] | None] = mapped_column(JSONB(none_as_null=True))
    conflicts: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB(none_as_null=True))
    processing_error: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))

    # --- Ревизия и активная попытка обработки ---
    revision: Mapped[int] = mapped_column(Integer, default=1, server_default=text("1"))
    validated_revision: Mapped[int | None] = mapped_column(Integer)
    attempt_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    attempt_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempt_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status_history: Mapped[list["RequestStatusHistory"]] = relationship(
        back_populates="request", passive_deletes="all",
    )

    # --- Назначение ---
    assigned_contractor_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True,
    )
    sla_deadline: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    estimated_arrival_minutes: Mapped[int | None] = mapped_column(
        Integer, nullable=True,
    )

    # --- Временные метки ---
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(),
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), onupdate=func.now(), nullable=True,
    )
    resolved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )

    # --- Прочее ---
    operator_notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    def __repr__(self) -> str:
        return f"<ServiceRequest {self.id} [{self.status.value}]>"
