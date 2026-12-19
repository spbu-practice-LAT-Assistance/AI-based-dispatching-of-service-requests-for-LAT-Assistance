"""Check dispatch readiness for the urban towing profile."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, get_args

from pydantic import TypeAdapter, ValidationError

from schemas.nlp import CONDITION_PATHS, EVIDENCE_PATHS, ServiceType
from schemas.request import Latitude, Longitude
from schemas.request_readiness import ReadinessCode
from services.nlp_facts import city_fact, loading_facts
from services.nlp_text import minimize_nlp_text
from services.request_merge import MergeResult
from services.request_normalization import normalize_request_fields


_WHEELS = "execution_conditions.wheels_locked"
_ACCESS = "execution_conditions.access_restricted"
_DETAILS = "execution_conditions.details"
_CONDITIONS = "execution_conditions"
_CONDITION_NAMES = frozenset(path.split(".", 1)[1] for path in CONDITION_PATHS)
_EQUIPMENT = "equipment_requirements"
_EXPLICIT_SOURCES = {"structured", "operator_confirmed"}
_SERVICE_TYPES = frozenset(get_args(ServiceType))
_COORDINATE_VALIDATORS = (TypeAdapter(Latitude), TypeAdapter(Longitude))
_GEOGRAPHY = {
    "city", "location_address", "location_lat", "location_lon",
    "destination_address", "destination_lat", "destination_lon",
}
_REVIEW_PATHS = _GEOGRAPHY | CONDITION_PATHS | {
    "service_type", "vehicle_category", "vehicle_brand", "vehicle_model", _CONDITIONS, _EQUIPMENT,
}
_CONFLICT_PATHS = EVIDENCE_PATHS | _GEOGRAPHY | {_CONDITIONS}
_PLACEHOLDERS = {
    "нет", "неизвестно", "не указан", "не указано", "уточню", "уточняется", "будет позже",
    "нет данных", "без адреса", "адрес отсутствует", "неизвестный адрес", "не определено",
    "адрес", "ориентир", "точка подачи", "точка назначения", "место подачи", "место назначения",
    "адрес неизвестен", "адрес не указан", "адрес уточняется", "адрес будет позже",
    "адрес подачи неизвестен", "адрес назначения неизвестен", "адрес подачи уточняется",
    "адрес назначения уточняется",
    "город неизвестен", "категория неизвестна", "unknown", "null", "none", "n a", "na", "tbd",
}


class ReadinessRevisionMismatch(ValueError):
    """The merge result or its snapshot belongs to a different revision."""


@dataclass(frozen=True)
class ReadinessBlocker:
    code: ReadinessCode
    paths: tuple[str, ...]


@dataclass(frozen=True)
class ReadinessResult:
    checked_revision: int
    ready: bool
    missing_fields: list[str]
    blocking_reasons: tuple[ReadinessBlocker, ...]


def _value(values: Mapping[str, Any], path: str) -> Any:
    if path in CONDITION_PATHS:
        conditions = values.get(_CONDITIONS)
        return conditions.get(path.split(".", 1)[1]) if isinstance(conditions, Mapping) else None
    return values.get(path)


def _source_problem(merged: MergeResult, path: str, revision: int) -> ReadinessCode | None:
    source = merged.field_sources.get(path)
    if path in CONDITION_PATHS:
        parent = merged.field_sources.get(_CONDITIONS, {})
        if parent.get("cleared") is True:
            return ReadinessCode.FIELD_CLEARED
        if source is None and parent.get("source") == "operator_confirmed":
            source = parent
    if source is None:
        return ReadinessCode.UNTRUSTED_SOURCE
    if source.get("cleared") is True:
        return ReadinessCode.FIELD_CLEARED

    source_name = source.get("source")
    source_revision = source.get("revision")
    if not isinstance(source_name, str) or type(source_revision) is not int or source_revision <= 0:
        return ReadinessCode.UNTRUSTED_SOURCE
    if source_name == "nlp":
        if source_revision != revision:
            return ReadinessCode.STALE_NLP_FACT
        if source.get("evidence_path") == path:
            return None
    if source_name in _EXPLICIT_SOURCES and source_revision <= revision:
        return None
    return ReadinessCode.UNTRUSTED_SOURCE


def _required_problem(
    merged: MergeResult, path: str, revision: int, value_problem: ReadinessCode | None,
) -> ReadinessCode | None:
    provenance = _source_problem(merged, path, revision)
    if provenance is ReadinessCode.FIELD_CLEARED:
        return provenance
    return value_problem or provenance


def _label(text: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", text.casefold()))


def _text_problem(value: Any, *, allow_numeric: bool = False) -> ReadinessCode | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return ReadinessCode.MISSING_FIELD
    if not isinstance(value, str):
        return ReadinessCode.INVALID_VALUE
    label = _label(value)
    if not label or label in _PLACEHOLDERS or (not allow_numeric and not any(char.isalpha() for char in value)):
        return ReadinessCode.INVALID_VALUE
    return None


def _address_problem(value: Any, city: Any) -> ReadinessCode | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return ReadinessCode.MISSING_FIELD
    if not isinstance(value, str) or len(value.strip()) > 500:
        return ReadinessCode.INVALID_VALUE
    without_prefix = re.sub(r"^(?:г\s*\.\s*|город\s+|г\s+)", "", value.strip(), flags=re.IGNORECASE)
    label = _label(without_prefix)
    city_candidate = re.sub(r"[‐‑–—]", "-", without_prefix.strip(" ,.;:—"))
    city_match = normalize_request_fields({"city": city_candidate})
    if (
        _text_problem(without_prefix) or len(label.split()) < 2
        or (isinstance(city, str) and label == _label(city))
        or "city" not in city_match.unmapped_paths
    ):
        return ReadinessCode.INSUFFICIENT_ADDRESS
    return None


def _location_check(
    merged: MergeResult, prefix: str, revision: int, unsupported: set[str],
) -> tuple[bool, list[ReadinessBlocker]]:
    address = f"{prefix}_address"
    coordinate_paths = (f"{prefix}_lat", f"{prefix}_lon")
    coordinates = tuple(merged.values.get(path) for path in coordinate_paths)
    address_shape = ReadinessCode.INVALID_VALUE if address in unsupported else _address_problem(
        merged.values.get(address), merged.values.get("city"),
    )
    address_problem = _required_problem(merged, address, revision, address_shape)

    reasons = []
    supplied_count = 0
    invalid_paths = []
    for path, value, validator in zip(coordinate_paths, coordinates, _COORDINATE_VALIDATORS, strict=True):
        if value is None:
            continue
        supplied_count += 1
        try:
            validator.validate_python(value)
        except (ValidationError, OverflowError):
            invalid_paths.append(path)

    if supplied_count == 1:
        reasons.append(ReadinessBlocker(ReadinessCode.INCOMPLETE_COORDINATES, coordinate_paths))
    if invalid_paths:
        reasons.append(ReadinessBlocker(ReadinessCode.INVALID_COORDINATE, tuple(invalid_paths)))
    if supplied_count == 2 and not invalid_paths and address_problem is not None:
        reasons.append(ReadinessBlocker(ReadinessCode.UNVERIFIED_COORDINATES, coordinate_paths))
    if address_problem is not None and (address_problem is not ReadinessCode.MISSING_FIELD or supplied_count == 0):
        paths = (address, *coordinate_paths) if address_problem is ReadinessCode.MISSING_FIELD else (address,)
        reasons.append(ReadinessBlocker(address_problem, paths))
    return address_problem is None, reasons


def _equipment_problem(
    merged: MergeResult, revision: int, *, special: bool, other_obstacle: bool, unsupported: bool,
) -> ReadinessCode | None:
    equipment = merged.values.get(_EQUIPMENT)
    if not special and (equipment is None or equipment == []):
        return None
    provenance = _source_problem(merged, _EQUIPMENT, revision)
    if provenance is ReadinessCode.FIELD_CLEARED:
        return provenance
    if equipment is None:
        return ReadinessCode.MISSING_FIELD
    if unsupported or not isinstance(equipment, list) or any(
        not isinstance(code, str) or not code.strip() for code in equipment
    ):
        return ReadinessCode.INVALID_VALUE
    if provenance is not None:
        return provenance
    if not equipment:
        return ReadinessCode.EQUIPMENT_REQUIRED
    if any(code != "wheel_dollies" for code in equipment):
        return ReadinessCode.UNKNOWN_EQUIPMENT
    if special and merged.field_sources.get(_EQUIPMENT, {}).get("source") not in _EXPLICIT_SOURCES:
        return ReadinessCode.EQUIPMENT_CONFIRMATION_REQUIRED
    if other_obstacle:
        return ReadinessCode.EQUIPMENT_COVERAGE_UNCONFIRMED
    return None


def _diagnostic_field(path: str) -> str:
    return _EQUIPMENT if path.startswith(f"{_EQUIPMENT}.") else path


def _selected_unsupported_fields(merged: MergeResult) -> set[str]:
    fields = set()
    for paths, from_nlp in (
        (merged.diagnostics.existing_unsupported_paths, False),
        (merged.diagnostics.nlp_unsupported_paths, True),
    ):
        for diagnostic_path in paths:
            path = _diagnostic_field(diagnostic_path)
            if path not in _REVIEW_PATHS:
                continue
            value = _value(merged.values, path)
            selected_from_nlp = merged.field_sources.get(path, {}).get("source") == "nlp"
            if value is None or selected_from_nlp != from_nlp:
                continue
            if path != _CONDITIONS or not isinstance(value, Mapping):
                fields.add(path)
    return fields


def validate_request_readiness(merged: MergeResult, *, revision: int) -> ReadinessResult:
    """Validate the selected values and review findings for one request revision."""
    snapshot_revision = merged.values.get("revision", revision)
    if (
        type(revision) is not int or revision <= 0
        or type(merged.input_revision) is not int or merged.input_revision != revision
        or type(snapshot_revision) is not int or snapshot_revision != revision
    ):
        raise ReadinessRevisionMismatch("readiness_revision_mismatch")

    missing: set[str] = set()
    reasons: set[ReadinessBlocker] = set()
    for conflict in merged.conflicts:
        # MS1.6.2 emits no verified resolution. A string alone cannot resolve a conflict.
        if conflict["blocking"]:
            path = conflict["field"]
            paths = (path,) if isinstance(path, str) and path in _CONFLICT_PATHS else ()
            reasons.add(ReadinessBlocker(ReadinessCode.BLOCKING_CONFLICT, paths))
    for diagnostic_path in merged.diagnostics.rejected_nlp_paths:
        path = _diagnostic_field(diagnostic_path)
        if path in _REVIEW_PATHS:
            reasons.add(ReadinessBlocker(ReadinessCode.REJECTED_NLP_FACT, (path,)))

    unsupported = _selected_unsupported_fields(merged)

    def require(path: str, value_problem: ReadinessCode | None) -> bool:
        problem = _required_problem(
            merged, path, revision, ReadinessCode.INVALID_VALUE if path in unsupported else value_problem,
        )
        if problem is not None:
            missing.add(path)
            reasons.add(ReadinessBlocker(problem, (path,)))
        return problem is None

    service = merged.values.get("service_type")
    original = merged.field_sources.get("service_type", {}).get("original_value")
    service_problem = _text_problem(service)
    if isinstance(service, str) and service.strip() and service not in _SERVICE_TYPES:
        service_problem = ReadinessCode.UNKNOWN_SERVICE
    if service is None and isinstance(original, str) and original.strip():
        service_problem = ReadinessCode.UNKNOWN_SERVICE
    require("service_type", service_problem)

    if service == "towing":
        require("city", _text_problem(merged.values.get("city")))
        require("vehicle_category", _text_problem(merged.values.get("vehicle_category"), allow_numeric=True))
        for prefix, group in (("location", "pickup_location"), ("destination", "destination_location")):
            usable, point_reasons = _location_check(merged, prefix, revision, unsupported)
            if not usable:
                missing.add(group)
            reasons.update(point_reasons)

        conditions = merged.values.get(_CONDITIONS)
        if conditions is not None and (
            not isinstance(conditions, Mapping) or conditions.keys() - _CONDITION_NAMES
        ):
            reasons.add(ReadinessBlocker(ReadinessCode.INVALID_VALUE, (_CONDITIONS,)))
        known_conditions = {}
        for path in (_WHEELS, _ACCESS):
            value = _value(merged.values, path)
            problem = None
            if value is None:
                problem = ReadinessCode.MISSING_FIELD
            elif not isinstance(value, bool):
                problem = ReadinessCode.INVALID_VALUE
            if require(path, problem):
                known_conditions[path] = value

        # Free request text can include unrelated comments. In a loading note
        # every substantive clause must be accounted for before admission.
        raw = merged.values.get("raw_text")
        prepared = minimize_nlp_text(raw) if isinstance(raw, str) else ""
        observations = [loading_facts(prepared)] if prepared else []
        # Dispatch also revalidates previously parsed cards, without a new extraction.
        if prepared and merged.field_sources.get("city", {}).get("source") == "nlp":
            pickup = city_fact(prepared)
            if pickup and pickup[0] != merged.values.get("city"):
                missing.add("city")
                reasons.add(ReadinessBlocker(ReadinessCode.BLOCKING_CONFLICT, ("city",)))
        details = _value(merged.values, _DETAILS)
        if details is not None and not (isinstance(details, str) and not details.strip()):
            problem = _required_problem(
                merged, _DETAILS, revision,
                ReadinessCode.INVALID_VALUE if _DETAILS in unsupported or not isinstance(details, str) else None,
            )
            if problem is not None:
                reasons.add(ReadinessBlocker(problem, (_DETAILS,)))
            else:
                note = loading_facts(details)
                observations.append(note)
                if note.unexplained:
                    missing.add(_DETAILS)
                    reasons.add(ReadinessBlocker(ReadinessCode.INVALID_VALUE, (_DETAILS,)))

        other_obstacle = known_conditions.get(_ACCESS) is True
        dollies = False
        for note in observations:
            for name in note.conflicts | note.flags.keys():
                path = f"{_CONDITIONS}.{name}"
                if path in known_conditions and (name in note.conflicts or known_conditions[path] != note.flags[name]):
                    missing.add(path)
                    reasons.add(ReadinessBlocker(ReadinessCode.BLOCKING_CONFLICT, (path,)))
            if note.special:
                other_obstacle = True
            if note.dollies:
                dollies = True
            if note.obstacle or (note.unresolved and len(known_conditions) == 2):
                missing.add(_DETAILS)
                reasons.add(ReadinessBlocker(ReadinessCode.INVALID_VALUE, (_DETAILS,)))
                if merged.values.get(_EQUIPMENT):
                    other_obstacle = True

        special = known_conditions.get(_WHEELS) is True or other_obstacle or dollies
        if special and any(note.no_equipment for note in observations):
            reasons.add(ReadinessBlocker(ReadinessCode.BLOCKING_CONFLICT, (_EQUIPMENT,)))
        problem = _equipment_problem(
            merged, revision, special=special, other_obstacle=other_obstacle, unsupported=_EQUIPMENT in unsupported,
        )
        if problem is not None:
            if special:
                missing.add(_EQUIPMENT)
            reasons.add(ReadinessBlocker(problem, (_EQUIPMENT,)))

        for path in unsupported & {"vehicle_brand", "vehicle_model"}:
            reasons.add(ReadinessBlocker(ReadinessCode.INVALID_VALUE, (path,)))
    elif isinstance(service, str) and service in _SERVICE_TYPES:
        reasons.add(ReadinessBlocker(ReadinessCode.UNSUPPORTED_DISPATCH_PROFILE, ("service_type",)))

    return ReadinessResult(
        checked_revision=revision,
        ready=not missing and not reasons,
        missing_fields=sorted(missing),
        blocking_reasons=tuple(sorted(reasons, key=lambda reason: (reason.code, reason.paths))),
    )
