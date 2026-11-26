from __future__ import annotations

import uuid
from datetime import datetime
from enum import Enum

from pydantic import BaseModel, ConfigDict, Field


# --- Enums (зеркало SQLAlchemy enums) ---

class RequestStatusEnum(str, Enum):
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


class PriorityEnum(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class SourceChannelEnum(str, Enum):
    PHONE = "phone"
    EMAIL = "email"
    CHAT = "chat"
    API = "api"
    WEB_FORM = "web_form"


# --- Вложенные модели ---

class ParsedRequestData(BaseModel):
    """Структурированные данные, извлечённые NLP из raw_text."""

    city: str | None = None
    vehicle_brand: str | None = None
    vehicle_model: str | None = None
    issue_type: str | None = None
    issue_details: str | None = None
    urgency_level: str | None = None
    additional_services: list[str] = Field(default_factory=list)


class ContractorAssignment(BaseModel):
    """Результат подбора подрядчика."""

    contractor_id: uuid.UUID
    contractor_name: str
    estimated_arrival_minutes: int
    distance_km: float
    rating: float


# --- CRUD-схемы ---

class ServiceRequestCreate(BaseModel):
    """Создание заявки — обязательные + опциональные поля."""

    raw_text: str
    client_name: str
    client_phone: str
    source_channel: SourceChannelEnum
    priority: PriorityEnum = PriorityEnum.MEDIUM

    # Опционально
    vehicle_brand: str | None = None
    vehicle_model: str | None = None
    vehicle_year: int | None = None
    vehicle_license_plate: str | None = None
    issue_type: str | None = None
    issue_description: str | None = None
    location_lat: float | None = None
    location_lon: float | None = None
    location_address: str | None = None
    external_id: str | None = None


class ServiceRequestUpdate(BaseModel):
    """Обновление заявки — все поля опциональны."""

    status: RequestStatusEnum | None = None
    priority: PriorityEnum | None = None
    raw_text: str | None = None
    client_name: str | None = None
    client_phone: str | None = None
    vehicle_brand: str | None = None
    vehicle_model: str | None = None
    vehicle_year: int | None = None
    vehicle_license_plate: str | None = None
    issue_type: str | None = None
    issue_description: str | None = None
    location_lat: float | None = None
    location_lon: float | None = None
    location_address: str | None = None
    operator_notes: str | None = None


class ServiceRequestResponse(BaseModel):
    """Полная модель заявки для API-ответа."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    external_id: str | None = None
    status: RequestStatusEnum
    priority: PriorityEnum
    source_channel: SourceChannelEnum
    raw_text: str
    parsed_data: dict | None = None
    ai_confidence_score: float | None = None
    client_name: str
    client_phone: str
    vehicle_brand: str | None = None
    vehicle_model: str | None = None
    vehicle_year: int | None = None
    vehicle_license_plate: str | None = None
    issue_type: str | None = None
    issue_description: str | None = None
    location_lat: float | None = None
    location_lon: float | None = None
    location_address: str | None = None
    assigned_contractor_id: uuid.UUID | None = None
    sla_deadline: datetime | None = None
    estimated_arrival_minutes: int | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    resolved_at: datetime | None = None
    operator_notes: str | None = None


class ServiceRequestListResponse(BaseModel):
    """Список заявок с пагинацией."""

    items: list[ServiceRequestResponse]
    total: int
    page: int
    size: int
