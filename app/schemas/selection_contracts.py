from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

from schemas.contractor_rating import RankingDiagnostics


class EscalationReason(StrEnum):
    """Причины эскалации подбора в модуль 5."""

    NO_CANDIDATES = "no_candidates"
    ALL_CANDIDATES_EXHAUSTED = "all_candidates_exhausted"
    WINDOW_TIMEOUT = "window_timeout"
    RANKING_UNAVAILABLE = "ranking_unavailable"


# --- Контракт МС2 <-> МС3 (ранжирование топ-10) ---


class RankingCandidateInput(BaseModel):
    """Кандидат, прошедший жёсткий фильтр МС2, для отправки в МС3."""

    contractor_id: str
    company_name: str
    service_types: list[str] = Field(default_factory=list)
    service_area: list[str] = Field(default_factory=list)
    vehicle_types: list[str] = Field(default_factory=list)
    rating: float | None = None
    avg_response_minutes: int | None = None
    active_requests_count: int = 0
    max_concurrent_requests: int = 1
    location_lat: float | None = None
    location_lon: float | None = None
    straight_line_distance_km: float | None = Field(default=None, ge=0)
    base_price: float | None = Field(default=None, ge=0)
    price_per_minute: float | None = Field(default=None, ge=0)


class RankingRequest(BaseModel):
    """Запрос от МС2 в МС3 на ранжирование отфильтрованных кандидатов (до 10)."""

    request_id: uuid.UUID
    request_revision: int = Field(ge=1)
    service_type: str
    city: str
    location_address: str
    destination_address: str
    location_lat: float | None = None
    location_lon: float | None = None
    destination_lat: float | None = None
    destination_lon: float | None = None
    vehicle_category: str
    wheels_locked: bool
    access_restricted: bool
    equipment_requirements: list[str] | None = None
    candidates: list[RankingCandidateInput] = Field(default_factory=list)


class RankedCandidate(BaseModel):
    """Один кандидат в отсортированном топ-10, возвращённом МС3."""

    contractor_id: str
    rank: int = Field(ge=1)
    score: float
    eta_to_pickup_seconds: float | None = Field(default=None, ge=0)
    distance_km: float | None = Field(default=None, ge=0)
    truck_id: str | None = None
    base_price: float | None = Field(default=None, ge=0)
    price_per_minute: float | None = Field(default=None, ge=0)
    estimated_price: float | None = Field(default=None, ge=0)
    explanation: dict[str, Any] = Field(default_factory=dict)


class RankingResponse(BaseModel):
    """Ответ МС3 с ранжированным топ-10 и версией правил."""

    rules_version: str
    candidates: list[RankedCandidate] = Field(default_factory=list)
    diagnostics: RankingDiagnostics | None = None


# --- Контракт МС2 -> МС5 (офферы, подтверждения и эскалации) ---


class OfferNotification(BaseModel):
    """Уведомление с предложением заказа очередному кандидату."""

    assignment_id: uuid.UUID
    attempt_id: uuid.UUID
    request_id: uuid.UUID
    contractor_id: str
    company_name: str
    contact_phone: str | None = None
    attempt_order: int = Field(ge=1)
    city: str
    location_address: str
    destination_address: str
    vehicle_category: str
    eta_to_pickup_seconds: float | None = None
    estimated_price: float | None = Field(default=None, ge=0)
    expires_at: datetime


class OfferDeliveryResult(BaseModel):
    """Результат отправки оффера через МС5."""

    delivered: bool
    channel: str
    external_message_id: str | None = None


class AssignmentConfirmedEvent(BaseModel):
    """Событие успешного назначения исполнителя для запуска SLA-контроля в МС5."""

    assignment_id: uuid.UUID
    request_id: uuid.UUID
    contractor_id: str
    estimated_arrival_minutes: int | None = None
    estimated_price: float | None = Field(default=None, ge=0)
    assigned_at: datetime


class EscalationEvent(BaseModel):
    """Событие эскалации в МС5 при невозможности автоматического назначения."""

    assignment_id: uuid.UUID | None = None
    request_id: uuid.UUID
    request_revision: int = Field(ge=1)
    reason: EscalationReason
    attempts_made: int = Field(ge=0)
    details: dict[str, Any] = Field(default_factory=dict)
    escalated_at: datetime


class EscalationResult(BaseModel):
    """Ответ МС5 о принятии эскалации."""

    accepted: bool
    escalation_id: str