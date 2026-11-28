"""Внутренний контракт результата извлечения, версия 1."""

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator
from pydantic_core import PydanticCustomError

from schemas.request import EquipmentCode, ExecutionConditions, PostgresInteger


ServiceType = Literal[
    "towing", "roadside_assistance", "jump_start", "vehicle_unlock",
    "engine_start", "wheel_change", "other_technical",
]
ExtractedText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
PRIVATE_NLP_FIELDS = frozenset({"location_address", "destination_address", "vehicle_vin", "vehicle_license_plate"})


class NLPExecutionConditions(ExecutionConditions):
    model_config = ConfigDict(revalidate_instances="always")

    details: ExtractedText | None = None


class NLPFields(BaseModel):
    """Факты, которые адаптер вправе извлечь из подготовленного текста."""

    model_config = ConfigDict(extra="forbid", revalidate_instances="always")

    service_type: ServiceType | None = None
    issue_type: Annotated[ExtractedText, Field(max_length=50)] | None = None
    issue_description: ExtractedText | None = None
    city: ExtractedText | None = None
    location_address: Annotated[ExtractedText, Field(max_length=500)] | None = None
    destination_address: Annotated[ExtractedText, Field(max_length=500)] | None = None
    vehicle_category: ExtractedText | None = None
    vehicle_brand: Annotated[ExtractedText, Field(max_length=100)] | None = None
    vehicle_model: Annotated[ExtractedText, Field(max_length=100)] | None = None
    vehicle_year: PostgresInteger | None = None
    vehicle_license_plate: Annotated[ExtractedText, Field(max_length=20)] | None = None
    vehicle_vin: ExtractedText | None = None
    execution_conditions: NLPExecutionConditions | None = None
    equipment_requirements: list[EquipmentCode] | None = None


CONDITION_PATHS = {f"execution_conditions.{key}" for key in NLPExecutionConditions.model_fields}
EVIDENCE_PATHS = (NLPFields.model_fields.keys() - {"execution_conditions"}) | CONDITION_PATHS
MISNESTED_PATHS = {"execution_conditions", *NLPExecutionConditions.model_fields}
MISNESTED_PATHS.update(f"fields.{path}" for path in EVIDENCE_PATHS | {"execution_conditions"})


class NLPResult(BaseModel):
    """Результат адаптера до объединения с данными заявки."""

    model_config = ConfigDict(extra="forbid", revalidate_instances="always")

    schema_version: Literal[1]
    provider: Literal["mock", "gigachat"]
    input_revision: Annotated[int, Field(strict=True, gt=0)]
    fields: NLPFields
    evidence: dict[str, str]
    ai_confidence_score: Annotated[float, Field(strict=True, ge=0, le=1, allow_inf_nan=False)] | None

    @field_validator("schema_version", mode="before")
    @classmethod
    def require_integer_version(cls, value: object) -> object:
        if type(value) is not int:
            raise ValueError("schema_version должна быть целым числом")
        return value

    @field_validator("evidence", mode="before")
    @classmethod
    def validate_evidence_keys(cls, value: object) -> object:
        if isinstance(value, dict):
            if value.keys() & MISNESTED_PATHS:
                raise PydanticCustomError("evidence_invalid_path_structure", "Требуются плоские пути листовых полей")
            if value.keys() - EVIDENCE_PATHS:
                raise PydanticCustomError("evidence_unknown_path", "Указан неизвестный путь evidence")
        return value

    @model_validator(mode="after")
    def validate_evidence_paths(self) -> Self:
        values = self.fields.model_dump(exclude_none=True)
        conditions = values.pop("execution_conditions", {})
        paths = values.keys() | {f"execution_conditions.{key}" for key in conditions}
        if self.evidence.keys() - paths:
            raise PydanticCustomError("evidence_extra_path", "Цитата указана для отсутствующего значения")
        if paths - self.evidence.keys():
            raise PydanticCustomError("evidence_missing", "Извлечённое значение не имеет цитаты")
        if any(not quote.strip() for quote in self.evidence.values()):
            raise PydanticCustomError("evidence_empty_quote", "Цитата evidence не может быть пустой")
        return self
