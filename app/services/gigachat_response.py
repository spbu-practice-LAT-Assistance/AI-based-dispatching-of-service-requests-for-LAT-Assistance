"""Транспортная схема GigaChat и преобразование к внутреннему контракту."""

from dataclasses import dataclass
from typing import Any, NoReturn

from schemas.nlp import NLPExecutionConditions, NLPFields, PRIVATE_NLP_FIELDS
from services.nlp import NLPDiagnostic, NLPInvalidResult

CONDITIONS = "execution_conditions"
FACT_FIELDS = NLPFields.model_fields.keys() - PRIVATE_NLP_FIELDS - {CONDITIONS}
CONDITION_FIELDS = NLPExecutionConditions.model_fields.keys()
FACT_PATHS = FACT_FIELDS | {f"{CONDITIONS}.{name}" for name in CONDITION_FIELDS}
WRAPPER_KEYS = {"value", "evidence"}


def _object_schema(properties: dict[str, Any], required: tuple[str, ...] = ()) -> dict[str, Any]:
    schema = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        schema["required"] = list(required)
    return schema


def _fact_schema(field: dict[str, Any]) -> dict[str, Any]:
    value_schema, = (option for option in field["anyOf"] if option.get("type") != "null")
    return _object_schema(
        {"value": value_schema, "evidence": {"type": "string", "minLength": 1}},
        ("value", "evidence"),
    )


def response_format() -> dict[str, Any]:
    fields = NLPFields.model_json_schema()["properties"]
    conditions = NLPExecutionConditions.model_json_schema()["properties"]
    facts = {name: _fact_schema(fields[name]) for name in sorted(FACT_FIELDS)}
    facts[CONDITIONS] = _object_schema({name: _fact_schema(field) for name, field in conditions.items()})
    # При strict руководство обещает вывод и необязательных полей. Здесь пропуск означает неизвестный факт.
    return {"type": "json_schema", "schema": _object_schema({"fields": _object_schema(facts)}, ("fields",))}


@dataclass(frozen=True)
class EvidenceReport:
    fields_present: bool
    evidence_present: bool
    fact_count: int
    evidence_path_count: int
    missing_paths: tuple[str, ...]


class GigaChatEvidenceMissing(NLPInvalidResult):
    def __init__(self, report: EvidenceReport) -> None:
        super().__init__(NLPDiagnostic.EVIDENCE_MISSING)
        self.report = report


def _reject_missing(
    fact_paths: set[str], evidence_paths: set[str], evidence_present: bool, report_missing: bool,
) -> NoReturn:
    if report_missing:
        raise GigaChatEvidenceMissing(EvidenceReport(
            fields_present=True,
            evidence_present=evidence_present,
            fact_count=len(fact_paths),
            evidence_path_count=len(evidence_paths),
            missing_paths=tuple(sorted(fact_paths - evidence_paths)),
        ))
    raise NLPInvalidResult(NLPDiagnostic.EVIDENCE_MISSING)


def unpack_response(
    content: dict[str, Any], *, report_missing: bool = False,
) -> tuple[dict[str, Any], dict[str, str]]:
    if content.keys() - {"fields", "evidence"}:
        raise NLPInvalidResult(NLPDiagnostic.FORBIDDEN_FIELDS)
    raw_fields = content.get("fields")
    if not isinstance(raw_fields, dict):
        raise NLPInvalidResult(NLPDiagnostic.SCHEMA_VIOLATION)
    if raw_fields.keys() - FACT_FIELDS - {CONDITIONS}:
        raise NLPInvalidResult(NLPDiagnostic.FORBIDDEN_FIELDS)
    raw_conditions = raw_fields.get(CONDITIONS, {})
    if not isinstance(raw_conditions, dict):
        raise NLPInvalidResult(NLPDiagnostic.SCHEMA_VIOLATION)
    if raw_conditions.keys() - CONDITION_FIELDS:
        raise NLPInvalidResult(NLPDiagnostic.FORBIDDEN_FIELDS)

    wrappers = {name: raw_fields[name] for name in raw_fields if name != CONDITIONS}
    wrappers.update({f"{CONDITIONS}.{name}": raw for name, raw in raw_conditions.items()})
    if "evidence" in content or any(not isinstance(raw, dict) for raw in wrappers.values()):
        # Старый формат нужен только для классификации отказа. Из него результат не создаётся.
        if any(isinstance(raw, dict) for raw in wrappers.values()):
            raise NLPInvalidResult(NLPDiagnostic.SCHEMA_VIOLATION)
        fact_paths = {path for path, raw in wrappers.items() if raw is not None}
        legacy_evidence = content.get("evidence", {})
        if not isinstance(legacy_evidence, dict):
            raise NLPInvalidResult(NLPDiagnostic.INVALID_EVIDENCE)
        evidence_paths = legacy_evidence.keys() & FACT_PATHS
        if fact_paths - evidence_paths:
            _reject_missing(fact_paths, evidence_paths, "evidence" in content, report_missing)
        raise NLPInvalidResult(NLPDiagnostic.SCHEMA_VIOLATION)

    fields: dict[str, Any] = {}
    evidence: dict[str, str] = {}
    for path, wrapper in wrappers.items():
        if wrapper.keys() - WRAPPER_KEYS:
            raise NLPInvalidResult(NLPDiagnostic.FORBIDDEN_FIELDS)
        if wrapper.get("value") is None:
            raise NLPInvalidResult(NLPDiagnostic.SCHEMA_VIOLATION)
        if "evidence" in wrapper:
            if not isinstance(wrapper["evidence"], str):
                raise NLPInvalidResult(NLPDiagnostic.INVALID_EVIDENCE)
            evidence[path] = wrapper["evidence"]
        group, dot, name = path.partition(".")
        if dot:
            fields.setdefault(group, {})[name] = wrapper["value"]
        else:
            fields[path] = wrapper["value"]
    if wrappers.keys() - evidence.keys():
        _reject_missing(set(wrappers), set(evidence), bool(evidence), report_missing)
    return fields, evidence
