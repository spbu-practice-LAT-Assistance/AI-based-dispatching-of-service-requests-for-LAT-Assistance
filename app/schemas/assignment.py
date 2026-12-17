from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator

from models.assignment import AssignmentStatus, AttemptStatus
from schemas.request import ExecutionConditions, ServiceRequestUpdate


# Вложенные поля запрашиваются отдельно, чтобы не заменить весь набор условий.
CLARIFIABLE_FIELDS = (set(ServiceRequestUpdate.model_fields) - {"expected_revision", "execution_conditions"}) | {
    f"execution_conditions.{name}" for name in ExecutionConditions.model_fields
}


class OperatorClarificationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    expected_revision: int = Field(strict=True, ge=1)
    fields: list[str] = Field(min_length=1, max_length=len(CLARIFIABLE_FIELDS))
    comment: str | None = Field(default=None, min_length=1, max_length=500, pattern=r"^[^\x00]*$")

    @field_validator("fields")
    @classmethod
    def validate_fields(cls, fields: list[str]) -> list[str]:
        if not set(fields) <= CLARIFIABLE_FIELDS:
            raise ValueError("Можно запросить только редактируемые поля заявки")
        return list(dict.fromkeys(fields))


class OperatorClarificationResponse(BaseModel):
    status: Literal["needs_clarification"] = "needs_clarification"
    request_id: uuid.UUID
    request_revision: int
    case_id: uuid.UUID
    missing_fields: list[str]
    comment: str | None


class OperatorAnswer(BaseModel):
    """Один полный ответ на конкретный случай МС5."""

    model_config = ConfigDict(extra="forbid")
    values: dict[str, JsonValue] = Field(min_length=1, max_length=len(CLARIFIABLE_FIELDS))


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


class RejectAttemptRequest(BaseModel):
    """Тело запроса при отказе исполнителя от предложенной заявки."""

    reason: str | None = Field(default=None, max_length=255)


class ProcessTimeoutsResponse(BaseModel):
    """Результат принудительной проверки просроченных попыток и SLA-окон."""

    processed_count: int
    processed_assignment_ids: list[uuid.UUID] = Field(default_factory=list)
