from __future__ import annotations

import uuid
from datetime import datetime
from enum import Enum
from typing import get_args, Annotated, Self

from pydantic import (
    BaseModel, ConfigDict, Field, JsonValue, ModelWrapValidatorHandler, StrictBool, StringConstraints, ValidationError,
    field_validator, model_validator,
)

from schemas.request_readiness import BlockingReason, ReadinessCode, ReadinessPath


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

TrimmedString = Annotated[str, StringConstraints(strip_whitespace=True)]
EquipmentCode = Annotated[TrimmedString, Field(min_length=1)]
Latitude = Annotated[float, Field(strict=True, ge=-90, le=90, allow_inf_nan=False)]
Longitude = Annotated[float, Field(strict=True, ge=-180, le=180, allow_inf_nan=False)]
PostgresInteger = Annotated[int, Field(strict=True, ge=-(2**31), le=2**31 - 1)]


class ExecutionConditions(BaseModel):
    """Явно сообщённые условия исполнения заявки."""

    model_config = ConfigDict(extra="forbid")

    wheels_locked: StrictBool | None = None
    access_restricted: StrictBool | None = None
    details: TrimmedString | None = None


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

class _ServiceRequestInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    raw_text: str | None = None
    client_name: Annotated[TrimmedString, Field(max_length=255)] | None = None
    client_phone: Annotated[TrimmedString, Field(max_length=20)] | None = None
    customer_id: uuid.UUID | None = None
    service_type: TrimmedString | None = Field(default=None, examples=["towing", "roadside_assistance"])
    vehicle_category: TrimmedString | None = None
    vehicle_brand: Annotated[TrimmedString, Field(max_length=100)] | None = None
    vehicle_model: Annotated[TrimmedString, Field(max_length=100)] | None = None
    vehicle_year: PostgresInteger | None = None
    vehicle_license_plate: Annotated[TrimmedString, Field(max_length=20)] | None = None
    vehicle_vin: TrimmedString | None = None
    issue_type: Annotated[TrimmedString, Field(max_length=50)] | None = None
    issue_description: TrimmedString | None = None
    city: TrimmedString | None = None
    location_lat: Latitude | None = None
    location_lon: Longitude | None = None
    location_address: Annotated[TrimmedString, Field(max_length=500)] | None = None
    destination_lat: Latitude | None = None
    destination_lon: Longitude | None = None
    destination_address: Annotated[TrimmedString, Field(max_length=500)] | None = None
    execution_conditions: ExecutionConditions | None = None
    equipment_requirements: list[EquipmentCode] | None = None


class ServiceRequestCreate(_ServiceRequestInput):
    """Приём текстовой, структурированной или комбинированной заявки."""

    source_channel: SourceChannelEnum
    telegram_chat_id: Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)] | None = None
    priority: PriorityEnum = PriorityEnum.MEDIUM
    external_id: Annotated[TrimmedString, Field(max_length=255)] | None = None

    @model_validator(mode="after")
    def validate_registration(self) -> Self:
        if self.telegram_chat_id is not None and self.source_channel != SourceChannelEnum.CHAT:
            raise ValueError("telegram_chat_id разрешён только для заявок из чата")
        if not any(
            value and value.strip()
            for value in (self.raw_text, self.service_type, self.issue_type, self.issue_description)
        ):
            raise ValueError("Укажите raw_text, service_type, issue_type или issue_description")
        if (self.location_lat is None) != (self.location_lon is None):
            raise ValueError("Укажите обе координаты места подачи или оставьте обе пустыми")
        if (self.destination_lat is None) != (self.destination_lon is None):
            raise ValueError("Укажите обе координаты места назначения или оставьте обе пустыми")
        return self


class ServiceRequestUpdate(_ServiceRequestInput):
    """Частичное изменение. Пару координат проверяют после объединения с заявкой."""

    priority: PriorityEnum | None = None
    operator_notes: TrimmedString | None = None
    # Транспортное поле: проверяется обработчиком отдельно от изменений ORM.
    expected_revision: int | None = Field(
        default=None,
        strict=True,
        ge=1,
        exclude=True,
        description="Ожидаемая ревизия заявки. При несовпадении PATCH возвращает 409.",
    )

    @field_validator("priority")
    @classmethod
    def reject_null_priority(cls, value: PriorityEnum | None) -> PriorityEnum:
        if value is None:
            raise ValueError("priority нельзя очистить")
        return value


class ServiceRequestResponse(BaseModel):
    """Полная модель заявки для API-ответа."""

    model_config = ConfigDict(from_attributes=True, hide_input_in_errors=True)

    id: uuid.UUID
    external_id: str | None = None
    status: RequestStatusEnum
    priority: PriorityEnum
    source_channel: SourceChannelEnum
    raw_text: str | None = None
    parsed_data: dict[str, JsonValue] | None = Field(
        default=None, description="Прежний результат Mock или публичная проекция NLPResult v1 без evidence.",
    )
    ai_confidence_score: float | None = None
    client_name: str | None = None
    client_phone: str | None = None
    customer_id: uuid.UUID | None = None
    service_type: str | None = None
    vehicle_category: str | None = None
    vehicle_brand: str | None = None
    vehicle_model: str | None = None
    vehicle_year: int | None = None
    vehicle_license_plate: str | None = None
    vehicle_vin: str | None = None
    issue_type: str | None = None
    issue_description: str | None = None
    city: str | None = None
    location_lat: float | None = None
    location_lon: float | None = None
    location_address: str | None = None
    destination_lat: float | None = None
    destination_lon: float | None = None
    destination_address: str | None = None
    execution_conditions: ExecutionConditions | None = None
    equipment_requirements: list[str] | None = None
    revision: int = 1
    validated_revision: int | None = None
    missing_fields: list[str] | None = None
    blocking_reasons: list[BlockingReason] | None = None
    assigned_contractor_id: uuid.UUID | None = None
    sla_deadline: datetime | None = None
    estimated_arrival_minutes: int | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    resolved_at: datetime | None = None
    operator_notes: str | None = None

    @model_validator(mode="wrap")
    @classmethod
    def project_processing_result(cls, value: object, handler: ModelWrapValidatorHandler[Self]) -> Self:
        response = handler(value)
        if isinstance(value, cls):
            # FastAPI can validate a response DTO again. Its NLP fields are already public.
            return response

        response.blocking_reasons = None
        data = response.parsed_data
        if data is None:
            return response

        # NLP uses the request types above as part of its internal schema.
        from schemas.nlp import NLPResult
        from schemas.parse_storage import DIRECT_NLP_KEYS, STORAGE_KEYS, StoredParseResult, public_nlp_data
        from services.request_processing import InvalidFieldSource, validate_field_sources

        try:
            if STORAGE_KEYS & data.keys():
                stored = StoredParseResult.model_validate(data)
                response.parsed_data = public_nlp_data(stored.nlp_result)
                readiness = stored.readiness
                expected_status = RequestStatusEnum.PARSED if readiness.ready else RequestStatusEnum.NEEDS_CLARIFICATION
                if (
                    response.status == expected_status
                    and readiness.checked_revision == response.validated_revision == response.revision
                ):
                    response.blocking_reasons = readiness.blocking_reasons
                    # Older rows may still carry a current-looking stamp for invalid provenance.
                    # Project the stale stamp conservatively without changing the saved card.
                    if readiness.ready and (
                        hasattr(value, "field_sources") or isinstance(value, dict) and "field_sources" in value
                    ):
                        sources = value["field_sources"] if isinstance(value, dict) else value.field_sources
                        try:
                            validate_field_sources(sources, response.revision, stored.nlp_result)
                        except InvalidFieldSource as exc:
                            response.validated_revision = None
                            paths = [path for path in exc.paths if path in get_args(ReadinessPath)]
                            response.blocking_reasons = [
                                BlockingReason(code=ReadinessCode.UNTRUSTED_SOURCE, paths=paths),
                            ]
            elif DIRECT_NLP_KEYS & data.keys():
                response.parsed_data = public_nlp_data(NLPResult.model_validate(data))
            else:
                response.parsed_data = ParsedRequestData.model_validate(data).model_dump(exclude_unset=True)
        except ValidationError:
            raise ValueError("Некорректный сохранённый результат обработки") from None
        return response


class ServiceRequestListResponse(BaseModel):
    """Список заявок с пагинацией."""

    items: list[ServiceRequestResponse]
    total: int
    page: int
    size: int
