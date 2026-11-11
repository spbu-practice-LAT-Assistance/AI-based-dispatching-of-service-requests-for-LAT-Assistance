import enum
import uuid

from sqlalchemy import DateTime, Enum, Float, Integer, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from database import Base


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
        Enum(RequestStatus, name="request_status", create_constraint=True, values_callable=lambda x: [e.value for e in x]),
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
    raw_text: Mapped[str] = mapped_column(Text, comment="Исходный текст обращения")
    parsed_data: Mapped[dict | None] = mapped_column(
        JSONB, nullable=True, comment="Структурированные поля после NLP",
    )
    ai_confidence_score: Mapped[float | None] = mapped_column(
        Float, nullable=True, comment="Уверенность NLP-модели (0-1)",
    )

    # --- Клиент ---
    client_name: Mapped[str] = mapped_column(String(255))
    client_phone: Mapped[str] = mapped_column(String(20))

    # --- Транспортное средство ---
    vehicle_brand: Mapped[str | None] = mapped_column(String(100), nullable=True)
    vehicle_model: Mapped[str | None] = mapped_column(String(100), nullable=True)
    vehicle_year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    vehicle_license_plate: Mapped[str | None] = mapped_column(String(20), nullable=True)

    # --- Проблема ---
    issue_type: Mapped[str | None] = mapped_column(
        String(50), nullable=True,
        comment="towing, flat_tire, battery, lockout, fuel, accident",
    )
    issue_description: Mapped[str | None] = mapped_column(Text, nullable=True)

    # --- Геолокация ---
    location_lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    location_lon: Mapped[float | None] = mapped_column(Float, nullable=True)
    location_address: Mapped[str | None] = mapped_column(String(500), nullable=True)

    # --- Назначение ---
    assigned_contractor_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True,
    )
    sla_deadline: Mapped[str | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )
    estimated_arrival_minutes: Mapped[int | None] = mapped_column(
        Integer, nullable=True,
    )

    # --- Временные метки ---
    created_at: Mapped[str] = mapped_column(
        DateTime(timezone=True), server_default=func.now(),
    )
    updated_at: Mapped[str | None] = mapped_column(
        DateTime(timezone=True), onupdate=func.now(), nullable=True,
    )
    resolved_at: Mapped[str | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )

    # --- Прочее ---
    operator_notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    def __repr__(self) -> str:
        return f"<ServiceRequest {self.id} [{self.status.value}]>"
