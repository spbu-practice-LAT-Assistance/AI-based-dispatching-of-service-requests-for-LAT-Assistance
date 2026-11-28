"""Versioned JSONB storage for an extraction and its readiness decision."""

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator

from schemas.nlp import NLPResult, PRIVATE_NLP_FIELDS
from schemas.request_readiness import BlockingReason


STORAGE_KEYS = frozenset({"storage_version", "nlp_result", "readiness"})
DIRECT_NLP_KEYS = frozenset(NLPResult.model_fields)


class StoredReadiness(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    checked_revision: Annotated[int, Field(strict=True, gt=0)]
    ready: StrictBool
    blocking_reasons: list[BlockingReason]

    @model_validator(mode="after")
    def check_decision(self) -> Self:
        if self.ready == bool(self.blocking_reasons):
            raise ValueError("Несогласованное решение о готовности")
        return self


class StoredParseResult(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    storage_version: Literal[1]
    nlp_result: NLPResult | None
    readiness: StoredReadiness

    @field_validator("storage_version", mode="before")
    @classmethod
    def check_version_type(cls, value: object) -> object:
        if type(value) is not int:
            raise ValueError("Требуется целая версия хранения")
        return value

    @model_validator(mode="after")
    def check_extraction_revision(self) -> Self:
        if self.nlp_result is not None and self.nlp_result.input_revision != self.readiness.checked_revision:
            raise ValueError("Несогласованные ревизии обработки")
        return self


def public_nlp_data(result: NLPResult | None) -> dict | None:
    if result is None:
        return None
    public = result.model_dump(mode="json", exclude={"evidence"})
    public["fields"] = result.fields.model_dump(mode="json", exclude=PRIVATE_NLP_FIELDS, exclude_unset=True)
    return public
