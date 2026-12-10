from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from models.assignment import AssignmentStatus, AttemptStatus


class RecommendationResponse(BaseModel):
    """Сохранённый снимок ранжирования топ-10 от МС3."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    request_id: uuid.UUID
    request_revision: int
    rules_version: str
    candidates: list[dict[str, Any]]
    created_at: datetime


class AssignmentAttemptResponse(BaseModel):
    """Состояние отдельной попытки предложения заказа исполнителю."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    assignment_id: uuid.UUID
    contractor_id: str
    truck_id: str | None = None
    attempt_order: int
    rank: int
    score: float | None = None
    eta_to_pickup_seconds: float | None = None
    base_price: float | None = None
    price_per_minute: float | None = None
    estimated_price: float | None = None
    status: AttemptStatus
    offered_at: datetime
    expires_at: datetime
    responded_at: datetime | None = None
    reason: str | None = None
    late_response_at: datetime | None = None


class AssignmentResponse(BaseModel):
    """Полное состояние процесса подбора и назначения по заявке."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    request_id: uuid.UUID
    request_revision: int
    recommendation_id: uuid.UUID | None = None
    status: AssignmentStatus
    assigned_contractor_id: str | None = None
    assigned_truck_id: str | None = None
    assigned_price: float | None = None
    current_attempt_order: int
    window_started_at: datetime
    window_expires_at: datetime
    escalation_reason: str | None = None
    escalation_details: dict[str, Any] | None = None
    completed_at: datetime | None = None
    created_at: datetime
    updated_at: datetime | None = None
    recommendation: RecommendationResponse | None = None
    attempts: list[AssignmentAttemptResponse] = Field(default_factory=list)


class AssignmentStatus(str, enum.Enum):
    """Статусы процесса назначения исполнителя."""

    SEARCHING = "searching"
    ASSIGNED = "assigned"
    COMPLETED = "completed"
    ESCALATED = "escalated"
    CANCELLED = "cancelled"


class RejectAttemptRequest(BaseModel):
    """Тело запроса при отказе исполнителя от предложенной заявки."""

    reason: str | None = Field(default=None, max_length=255)


class ProcessTimeoutsResponse(BaseModel):
    """Результат принудительной проверки просроченных попыток и SLA-окон."""

    processed_count: int
    processed_assignment_ids: list[uuid.UUID] = Field(default_factory=list)