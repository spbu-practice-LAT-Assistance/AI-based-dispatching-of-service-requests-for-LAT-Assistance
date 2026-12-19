from typing import Any

from models.request import ServiceRequest
from schemas.request import ExecutionConditions, ParsedRequestData
from services.request_merge import nlp_owned_paths, remove_stale_nlp_fields


MOCK_ENRICHMENT_FIELDS = {
    "vehicle_brand": "vehicle_brand",
    "vehicle_model": "vehicle_model",
    "issue_type": "issue_type",
    "issue_description": "issue_details",
    "city": "city",
}


class ConfirmedInputConflict(ValueError):
    """Обычное уточнение попыталось заменить подтверждённое значение."""


def should_record_structured(value: Any, changed: bool, source: dict[str, Any]) -> bool:
    if source.get("source") == "operator_confirmed":
        if changed:
            raise ConfirmedInputConflict
        return False
    return changed or source.get("source") != "structured" or (value is None and not source.get("cleared"))


def structured_sources(
    previous: dict[str, dict[str, Any]],
    supplied: dict[str, Any],
    revision: int,
) -> dict[str, dict[str, Any]]:
    """Сохраняет происхождение входных значений, не дублируя сами значения."""
    sources = previous.copy()
    for field, value in supplied.items():
        paths = {field: value}
        if field == "execution_conditions":
            if isinstance(value, dict) and value:
                parent = sources.pop(field, {})
                if parent.get("cleared") is True:
                    # Непереданные поля сохраняют ревизию и входной путь полной очистки.
                    for key in ExecutionConditions.model_fields:
                        if key not in value:
                            sources[f"{field}.{key}"] = parent.copy()
                paths = {f"{field}.{key}": item for key, item in value.items()}
            else:
                sources = {key: entry for key, entry in sources.items() if not key.startswith(f"{field}.")}
        for path, item in paths.items():
            entry = {"source": "structured", "revision": revision, "input_path": path}
            if item is None:
                entry["cleared"] = True
            sources[path] = entry
    return sources


def prepare_input_changes(
    request: ServiceRequest,
    proposed: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Готовит новые значения и происхождение до присваивания их ORM-объекту."""
    changes: dict[str, Any] = {}
    supplied: dict[str, Any] = {}
    sources = (request.field_sources or {}).copy()
    # A point belongs to its address. Never combine a new address with an old component.
    proposed = proposed.copy()
    for prefix in ("location", "destination"):
        address = f"{prefix}_address"
        if address in proposed and proposed[address] != getattr(request, address):
            for axis in ("lat", "lon"):
                path = f"{prefix}_{axis}"
                if getattr(request, path) is not None:
                    proposed.setdefault(path, None)
    for field, value in proposed.items():
        current = getattr(request, field)
        source = sources.get(field, {})
        if field == "execution_conditions" and isinstance(value, dict):
            existing = current or {}
            merged = {**existing, **value}
            if source.get("source") == "operator_confirmed":
                should_record_structured(merged, merged != existing, source)
                continue
            if value and source.get("cleared") is True:
                merged = {**dict.fromkeys(ExecutionConditions.model_fields), **value}
            supplied_keys = {
                key: item for key, item in value.items()
                if should_record_structured(
                    item, key not in existing or existing[key] != item, sources.get(f"{field}.{key}", {}),
                )
            }
            if supplied_keys:
                supplied[field] = supplied_keys
            if merged != existing:
                changes[field] = merged
            continue
        if field == "execution_conditions" and any(
            path.startswith("execution_conditions.") and entry.get("source") == "operator_confirmed"
            for path, entry in sources.items()
        ):
            raise ConfirmedInputConflict
        changed = value != current
        if should_record_structured(value, changed, source):
            supplied[field] = value
        if changed:
            changes[field] = value

    sources = structured_sources(sources, supplied, request.revision + 1)
    if "raw_text" in changes:
        # Сначала фиксируем переданные поля, включая значения из прежнего NLP,
        # которые клиент явно указал в том же PATCH.
        roots = sorted({path.split(".", 1)[0] for path in nlp_owned_paths(sources)})
        current = {root: getattr(request, root) for root in roots}
        proposed_values = {root: changes.get(root, value) for root, value in current.items()}
        remaining, sources, _ = remove_stale_nlp_fields(proposed_values, sources)
        for root, value in current.items():
            new_value = remaining.get(root)
            if new_value != value:
                changes[root] = new_value
            else:
                changes.pop(root, None)

    return changes, sources


def enrich_from_mock(request: ServiceRequest, parsed: ParsedRequestData) -> None:
    sources = (request.field_sources or {}).copy()
    for field, parsed_field in MOCK_ENRICHMENT_FIELDS.items():
        value = getattr(parsed, parsed_field)
        if value and not getattr(request, field) and sources.get(field, {}).get("source") not in {
            "structured", "operator_confirmed",
        }:
            setattr(request, field, value)
            sources[field] = {"source": "nlp", "revision": request.revision, "parsed_field": parsed_field}
    if sources != (request.field_sources or {}):
        request.field_sources = sources


def clear_validation(request: ServiceRequest) -> None:
    request.validated_revision = None
    request.missing_fields = None
    request.conflicts = None
    request.processing_error = None
    request.attempt_id = None
    request.attempt_started_at = None
    request.attempt_expires_at = None
