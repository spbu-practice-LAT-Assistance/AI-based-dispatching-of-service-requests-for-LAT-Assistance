"""Merge a request snapshot with one checked extraction of the same revision."""

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, TypedDict

from pydantic import ValidationError

from schemas.nlp import CONDITION_PATHS, EVIDENCE_PATHS, NLPResult
from services.mock_nlp import VEHICLE_MODELS
from services.request_normalization import normalize_nlp_fields, normalize_request_fields


_CONDITIONS = "execution_conditions"
_PROTECTED_SOURCES = {"structured", "operator_confirmed"}
NONBLOCKING_CONFLICT_FIELDS = frozenset({"issue_type", "issue_description"})
_SCALAR_PATHS = tuple(sorted(EVIDENCE_PATHS - CONDITION_PATHS))
_CONDITION_PATHS = tuple(sorted(CONDITION_PATHS))
_OTHER_PATHS = tuple(sorted(EVIDENCE_PATHS - {"vehicle_brand", "vehicle_model"}))
_KNOWN_MODELS = frozenset(model.casefold() for models in VEHICLE_MODELS.values() for model in models)


class NLPRevisionMismatch(ValueError):
    """The extraction does not belong to the revision being merged."""


class InvalidMergeNLPResult(ValueError):
    """The result no longer satisfies the internal NLP v1 schema."""


class MergeConflict(TypedDict):
    field: str
    selected_value: Any
    alternative_value: Any
    selected_source: str
    alternative_source: str
    blocking: bool
    resolution: str | None


@dataclass(frozen=True)
class MergeDiagnostics:
    """Rejected NLP paths can require review even without a corresponding conflict."""

    removed_nlp_paths: tuple[str, ...]
    rejected_nlp_paths: tuple[str, ...]
    legacy_unknown_paths: tuple[str, ...]
    existing_unmapped_paths: tuple[str, ...]
    existing_unsupported_paths: tuple[str, ...]
    nlp_unmapped_paths: tuple[str, ...]
    nlp_unsupported_paths: tuple[str, ...]


@dataclass(frozen=True)
class MergeResult:
    values: dict[str, Any] = field(repr=False)
    field_sources: dict[str, dict[str, Any]] = field(repr=False)
    conflicts: list[MergeConflict] = field(repr=False)
    diagnostics: MergeDiagnostics
    input_revision: int


def nlp_owned_paths(field_sources: Mapping[str, Mapping[str, Any]]) -> tuple[str, ...]:
    return tuple(sorted(path for path in EVIDENCE_PATHS if field_sources.get(path, {}).get("source") == "nlp"))


def remove_stale_nlp_fields(
    fields: Mapping[str, Any], field_sources: Mapping[str, Mapping[str, Any]],
) -> tuple[dict[str, Any], dict[str, dict[str, Any]], tuple[str, ...]]:
    """Drop only paths that can be extracted and were owned by the preceding NLP result."""
    values = deepcopy(dict(fields))
    sources = {path: deepcopy(dict(source)) for path, source in field_sources.items()}
    removed = nlp_owned_paths(sources)
    for path in removed:
        del sources[path]
        if path not in CONDITION_PATHS:
            values.pop(path, None)
            continue
        conditions = values.get(_CONDITIONS)
        name = path.split(".", 1)[1]
        if isinstance(conditions, dict) and name in conditions:
            del conditions[name]
            if not conditions and _CONDITIONS not in sources:
                del values[_CONDITIONS]
    return values, sources, removed


def _leaf_values(fields: Mapping[str, Any]) -> dict[str, Any]:
    leaves = {path: fields[path] for path in _SCALAR_PATHS if path in fields}
    conditions = fields.get(_CONDITIONS)
    if isinstance(conditions, dict):
        for path in _CONDITION_PATHS:
            name = path.split(".", 1)[1]
            if name in conditions:
                leaves[path] = conditions[name]
    return leaves


def _store(values: dict[str, Any], path: str, value: Any) -> None:
    if path in CONDITION_PATHS:
        if values.get(_CONDITIONS) is None:
            values[_CONDITIONS] = {}
        values[_CONDITIONS][path.split(".", 1)[1]] = value
    else:
        values[path] = value


def _has_value(value: Any) -> bool:
    return bool(value.strip()) if isinstance(value, str) else value is not None


def _known_model_for_another_brand(model: Any, brand: Any) -> bool:
    if not isinstance(model, str) or not isinstance(brand, str) or brand not in VEHICLE_MODELS:
        return False
    key = " ".join(model.split()).casefold()
    return key in _KNOWN_MODELS and all(name.casefold() != key for name in VEHICLE_MODELS[brand])


def merge_request_fields(
    fields: Mapping[str, Any],
    field_sources: Mapping[str, Mapping[str, Any]] | None,
    nlp_result: NLPResult | None,
    *,
    revision: int,
    contradicted_nlp: frozenset[str] = frozenset(),
) -> MergeResult:
    """Use the current snapshot for higher-priority decisions and replace its old NLP facts."""
    if type(revision) is not int or revision <= 0 or (nlp_result is not None and nlp_result.input_revision != revision):
        raise NLPRevisionMismatch("nlp_revision_mismatch")
    try:
        checked = NLPResult.model_validate(nlp_result) if nlp_result is not None else None
    except ValidationError:
        raise InvalidMergeNLPResult("invalid_merge_nlp_result") from None

    values, sources, removed = remove_stale_nlp_fields(fields, field_sources or {})
    conflicts: list[MergeConflict] = []
    rejected: set[str] = set()
    condition_source = sources.get(_CONDITIONS, {})
    whole_object_cleared = condition_source.get("cleared") is True
    whole_object_confirmed = condition_source.get("source") == "operator_confirmed"
    if whole_object_cleared:
        values[_CONDITIONS] = None
    conditions_supported = values.get(_CONDITIONS) is None or isinstance(values[_CONDITIONS], dict)

    for path in sorted(EVIDENCE_PATHS):
        if sources.get(path, {}).get("cleared") is True and (
            path not in CONDITION_PATHS or (conditions_supported and not whole_object_cleared)
        ):
            _store(values, path, None)

    service_source = sources.get("service_type", {})
    comparison = values.copy()
    if service_source.get("cleared") is True or comparison.get("service_type") is not None:
        service_source.pop("original_value", None)
    elif "original_value" in service_source:
        comparison["service_type"] = service_source["original_value"]

    present = _leaf_values(comparison)
    for path, value in present.items():
        if (
            _has_value(value)
            and not sources.get(path, {}).get("source")
            and not (whole_object_confirmed and path in CONDITION_PATHS)
        ):
            sources[path] = {**sources.get(path, {}), "source": "legacy_unknown"}

    existing = normalize_request_fields(comparison)
    incoming = normalize_nlp_fields(checked) if checked is not None else normalize_request_fields({})
    existing_leaves = _leaf_values(existing.values)
    incoming_leaves = _leaf_values(incoming.values)
    existing_unmapped = set(existing.unmapped_paths)
    incoming_unmapped = set(incoming.unmapped_paths)

    def conflict(path: str, alternative: Any, source: str) -> None:
        conflicts.append({
            "field": path,
            "selected_value": deepcopy(_leaf_values(values).get(path)),
            "alternative_value": deepcopy(alternative),
            "selected_source": source, "alternative_source": "nlp",
            "blocking": path not in NONBLOCKING_CONFLICT_FIELDS, "resolution": None,
        })

    def merge_path(path: str) -> None:
        source = sources.get(path, {})
        source_name = (
            "operator_confirmed" if whole_object_confirmed and path in CONDITION_PATHS
            else source.get("source") or "legacy_unknown"
        )
        current = existing_leaves.get(path)
        if path in existing_leaves and source_name != "legacy_unknown":
            _store(values, path, current)
        if path == "service_type" and path in existing_unmapped:
            sources[path]["original_value"] = deepcopy(present[path])
            values[path] = None
        candidate = incoming_leaves.get(path)
        if candidate is None:
            return
        if path in CONDITION_PATHS and whole_object_cleared:
            conflict(path, candidate, condition_source.get("source") or "legacy_unknown")
            return
        if path in CONDITION_PATHS and not conditions_supported:
            rejected.add(path)
            return
        protected = source_name in _PROTECTED_SOURCES or source.get("cleared") is True or _has_value(current)
        if protected:
            unsupported = any(item == path or item.startswith(f"{path}.") for item in existing.unsupported_paths)
            if unsupported or current != candidate:
                conflict(path, candidate, source_name)
            return
        if path in contradicted_nlp:
            rejected.add(path)
        if path in rejected:
            return
        _store(values, path, candidate)
        sources[path] = {"source": "nlp", "revision": revision, "evidence_path": path}

    previous_brand = existing_leaves.get("vehicle_brand")
    proposed_brand = incoming_leaves.get("vehicle_brand")
    brand_source = sources.get("vehicle_brand", {})
    if (
        not _has_value(previous_brand)
        and brand_source.get("source") not in _PROTECTED_SOURCES
        and brand_source.get("cleared") is not True
        and _known_model_for_another_brand(present.get("vehicle_model"), proposed_brand)
    ):
        rejected.add("vehicle_brand")
    merge_path("vehicle_brand")
    accepted_brand = normalize_request_fields({"vehicle_brand": values.get("vehicle_brand")}).values["vehicle_brand"]

    proposed_model = incoming.original_values.get("vehicle_model")
    if proposed_model is not None and (
        (proposed_brand is not None and proposed_brand != accepted_brand)
        or _known_model_for_another_brand(proposed_model, accepted_brand)
    ):
        rejected.add("vehicle_model")

    for model_leaves, unmapped, raw_model in (
        (existing_leaves, existing_unmapped, present.get("vehicle_model")),
        (incoming_leaves, incoming_unmapped, proposed_model),
    ):
        if "vehicle_model" in model_leaves:
            model = normalize_request_fields({"vehicle_model": raw_model, "vehicle_brand": accepted_brand})
            model_leaves["vehicle_model"] = model.values["vehicle_model"]
            unmapped.discard("vehicle_model")
            if "vehicle_model" in model.unmapped_paths:
                unmapped.add("vehicle_model")
    merge_path("vehicle_model")
    for path in _OTHER_PATHS:
        merge_path(path)

    diagnostics = MergeDiagnostics(
        removed_nlp_paths=removed,
        rejected_nlp_paths=tuple(sorted(rejected)),
        legacy_unknown_paths=tuple(sorted(
            path for path, source in sources.items() if source.get("source") == "legacy_unknown"
        )),
        existing_unmapped_paths=tuple(sorted(existing_unmapped)),
        existing_unsupported_paths=existing.unsupported_paths,
        nlp_unmapped_paths=tuple(sorted(incoming_unmapped)),
        nlp_unsupported_paths=incoming.unsupported_paths,
    )
    return MergeResult(values, sources, sorted(conflicts, key=lambda item: item["field"]), diagnostics, revision)
