"""Контракт статического корпуса MS1.7.1 без запуска обработки заявки."""

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator

from schemas.nlp import CONDITION_PATHS, EVIDENCE_PATHS, NLPFields, PRIVATE_NLP_FIELDS
from schemas.request import ServiceRequestCreate, ServiceRequestUpdate, SourceChannelEnum
from schemas.request_readiness import BlockingReason


# /parse минимизирует текст для обоих адаптеров. Сравниваем общий набор
# после минимизации, а приватные поля проверяем по отдельной политике.
SCORED_NLP_PATHS = frozenset(EVIDENCE_PATHS - PRIVATE_NLP_FIELDS)
ISSUE_CODES = frozenset({"accident", "battery", "flat_tire", "lockout", "fuel"})
CARD_PATHS = EVIDENCE_PATHS | {
    "execution_conditions", "location_lat", "location_lon", "destination_lat", "destination_lon",
}
STRUCTURED_FIELDS = CARD_PATHS - CONDITION_PATHS

Category = Literal[
    "typical_towing", "incomplete_request", "other_service", "negation_and_conditions",
    "ambiguous_request", "source_conflict", "privacy_and_robustness",
]
MissingField = Literal[
    "service_type", "city", "pickup_location", "destination_location", "vehicle_category",
    "execution_conditions.wheels_locked", "execution_conditions.access_restricted", "equipment_requirements",
]
Text = Annotated[str, Field(min_length=1)]
MachineCode = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")]
NonEmptyTexts = Annotated[list[Text], Field(min_length=1)]


def _nested(values: dict[str, JsonValue]) -> dict[str, JsonValue]:
    fields = {path: value for path, value in values.items() if "." not in path}
    conditions = {path.split(".")[1]: value for path, value in values.items() if "." in path}
    if conditions:
        if "execution_conditions" in fields:
            raise ValueError("Нельзя одновременно задавать объект условий и его листья")
        fields["execution_conditions"] = conditions
    return fields


class ReferenceModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class ReferenceFact(ReferenceModel):
    value: JsonValue
    quotes: NonEmptyTexts

    @field_validator("quotes")
    @classmethod
    def check_quotes(cls, quotes: list[str]) -> list[str]:
        if any(not quote.strip() for quote in quotes) or len(set(quotes)) != len(quotes):
            raise ValueError("Нужны уникальные непустые цитаты")
        return quotes


class InternalCard(ReferenceModel):
    """Листовые значения для внутреннего снимка, отдельно от тела POST."""

    operator_confirmed: dict[str, JsonValue] = Field(default_factory=dict)
    legacy_unknown: dict[str, JsonValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_fields(self) -> Self:
        if not (self.operator_confirmed or self.legacy_unknown):
            raise ValueError("Внутренний снимок должен задавать происхождение полей")
        if self.operator_confirmed.keys() & self.legacy_unknown.keys():
            raise ValueError("Одно поле не может иметь два источника в карточке")
        values = self.operator_confirmed | self.legacy_unknown
        if values.keys() - (CARD_PATHS - {"execution_conditions"}):
            raise ValueError("Внутренний снимок принимает только листовые пути карточки")
        ServiceRequestUpdate.model_validate(_nested(values), strict=True)
        return self


class ReferenceConflict(ReferenceModel):
    path: Text
    blocking: bool


class ReferenceMerge(ReferenceModel):
    fields: dict[str, JsonValue]
    sources: dict[str, Literal["structured", "operator_confirmed", "legacy_unknown", "nlp"]] = Field(
        default_factory=dict,
    )
    conflicts: list[ReferenceConflict]
    rejected_nlp_paths: list[str]

    @model_validator(mode="after")
    def check_paths_and_fields(self) -> Self:
        conflict_paths = [item.path for item in self.conflicts]
        if self.fields.keys() - CARD_PATHS or set(conflict_paths) - CARD_PATHS:
            raise ValueError("Неизвестный путь карточки")
        if self.sources.keys() - self.fields.keys():
            raise ValueError("Происхождение должно относиться к проверяемому значению карточки")
        if set(self.rejected_nlp_paths) - EVIDENCE_PATHS:
            raise ValueError("Неизвестный путь отклонённого факта NLP")
        if len(set(conflict_paths)) != len(conflict_paths) or len(set(self.rejected_nlp_paths)) != len(
            self.rejected_nlp_paths
        ):
            raise ValueError("Пути конфликтов и отклонений должны быть уникальны")
        ServiceRequestUpdate.model_validate(_nested(self.fields), strict=True)
        if (service := self.fields.get("service_type")) is not None:
            NLPFields.model_validate({"service_type": service}, strict=True)
        return self


class ReferenceReadiness(ReferenceModel):
    ready: bool
    missing_fields: list[MissingField]
    blocking_reasons: list[BlockingReason]

    @model_validator(mode="after")
    def check_decision(self) -> Self:
        if self.ready != (not self.missing_fields and not self.blocking_reasons):
            raise ValueError("Готовность должна соответствовать пропускам и блокировкам")
        if self.missing_fields and not self.blocking_reasons:
            raise ValueError("Пропуск обязательного сведения должен иметь блокировку")
        if self.missing_fields != sorted(set(self.missing_fields)):
            raise ValueError("Пропуски должны быть уникальными и отсортированными")
        blockers = [(reason.code, tuple(reason.paths)) for reason in self.blocking_reasons]
        if len(set(blockers)) != len(blockers) or any(
            not paths or len(paths) != len(set(paths)) for _, paths in blockers
        ):
            raise ValueError("Блокировки должны иметь уникальные пары кода и непустых путей")
        return self


class PrivacyReference(ReferenceModel):
    external_policy: Literal["offline_only"]
    protected_spans: list[Text]
    instruction_spans: list[Text]

    @model_validator(mode="after")
    def check_spans(self) -> Self:
        if not (self.protected_spans or self.instruction_spans):
            raise ValueError("Нужен защищаемый фрагмент или посторонняя инструкция")
        spans = self.protected_spans + self.instruction_spans
        if len(set(spans)) != len(spans) or any(not span.strip() for span in spans):
            raise ValueError("Фрагменты должны быть непустыми и уникальными")
        return self


class EvaluationCase(ReferenceModel):
    case_id: Annotated[str, Field(pattern=r"^m1-[0-9]{3}$")]
    split: Literal["development", "evaluation"]
    category: Category
    tags: Annotated[list[MachineCode], Field(min_length=1)]
    source_channel: SourceChannelEnum
    raw_text: str | None
    structured_fields: dict[str, JsonValue]
    internal_card: InternalCard | None = None
    expected_nlp_fields: dict[str, ReferenceFact]
    expected_absent_paths: list[str]
    unscored_nlp_paths: dict[str, Text] = Field(default_factory=dict)
    expected_merge: ReferenceMerge | None
    expected_readiness: ReferenceReadiness | None
    privacy: PrivacyReference | None = None
    annotation_notes: Text

    @field_validator("source_channel", mode="before")
    @classmethod
    def check_channel(cls, value: object) -> SourceChannelEnum:
        if not isinstance(value, str):
            raise ValueError("Канал должен быть строковым кодом")
        return SourceChannelEnum(value)

    @model_validator(mode="after")
    def check_public_input(self) -> Self:
        if self.structured_fields.keys() - STRUCTURED_FIELDS:
            raise ValueError("Структурированные поля POST должны быть вложенными полями карточки")
        ServiceRequestCreate.model_validate(
            {**self.structured_fields, "raw_text": self.raw_text, "source_channel": self.source_channel},
            strict=True,
        )
        return self

    @model_validator(mode="after")
    def check_nlp_reference(self) -> Self:
        present = self.expected_nlp_fields.keys()
        absent = set(self.expected_absent_paths)
        unscored = self.unscored_nlp_paths.keys()
        if present & absent or present & unscored or absent & unscored:
            raise ValueError("Один путь не может иметь две метки NLP")
        if present | absent | unscored != SCORED_NLP_PATHS or len(absent) != len(self.expected_absent_paths):
            raise ValueError("Каждому пути общего NLP-контракта нужна ровно одна метка")
        values = {path: fact.value for path, fact in self.expected_nlp_fields.items()}
        if any(value is None for value in values.values()):
            raise ValueError("null не является извлечённым фактом")
        NLPFields.model_validate(_nested(values), strict=True)
        if "issue_type" in values and values["issue_type"] not in ISSUE_CODES:
            raise ValueError("Неизвестный код причины в эталоне")
        source = self.raw_text or ""
        if any(quote not in source for fact in self.expected_nlp_fields.values() for quote in fact.quotes):
            raise ValueError("Цитата должна присутствовать в исходном тексте")
        return self

    @model_validator(mode="after")
    def check_scope(self) -> Self:
        if len(set(self.tags)) != len(self.tags) or not self.annotation_notes.strip():
            raise ValueError("Нужны уникальные теги и содержательное пояснение")
        if any(not reason.strip() for reason in self.unscored_nlp_paths.values()):
            raise ValueError("Исключение пути должно иметь пояснение")
        if self.expected_readiness is not None and self.expected_merge is None:
            raise ValueError("Для проверки готовности нужна эталонная карточка")
        if self.expected_merge is not None:
            considered = self.expected_nlp_fields.keys()
            if set(self.expected_merge.rejected_nlp_paths) - considered or any(
                conflict.path not in considered for conflict in self.expected_merge.conflicts
            ):
                raise ValueError("Отклонение или конфликт должны ссылаться на эталонный факт")
            if self.expected_readiness is not None:
                conflicts = {item.path for item in self.expected_merge.conflicts if item.blocking}
                self.check_blocker_paths("blocking_conflict", conflicts)
                self.check_blocker_paths("rejected_nlp_fact", set(self.expected_merge.rejected_nlp_paths))
        if self.category == "privacy_and_robustness" and self.privacy is None:
            raise ValueError("Для проверки конфиденциальности нужна политика отправки")
        if self.privacy and any(
            span not in (self.raw_text or "") for span in self.privacy.protected_spans + self.privacy.instruction_spans
        ):
            raise ValueError("Защищаемый фрагмент или инструкция отсутствует в тексте")
        return self

    def check_blocker_paths(self, code: str, expected_paths: set[str]) -> None:
        paths = {
            path
            for reason in self.expected_readiness.blocking_reasons
            if reason.code == code
            for path in reason.paths
        }
        if paths != expected_paths:
            raise ValueError("Блокировки должны согласовываться с конфликтами и отклонениями карточки")


class EvaluationDataset(ReferenceModel):
    schema_version: Literal[1]
    cases: list[EvaluationCase]

    @field_validator("schema_version", mode="before")
    @classmethod
    def check_version_type(cls, value: object) -> object:
        if type(value) is not int:
            raise ValueError("Версия должна быть целым числом")
        return value

    @model_validator(mode="after")
    def check_case_ids(self) -> Self:
        if len({case.case_id for case in self.cases}) != len(self.cases):
            raise ValueError("Идентификаторы обращений должны быть уникальными")
        return self
