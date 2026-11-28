"""Normalize one source of request fields before they are merged."""

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, get_args

from pydantic import TypeAdapter, ValidationError

from schemas.nlp import NLPResult, ServiceType
from schemas.request import ExecutionConditions, PostgresInteger
from services.mock_nlp import CITIES, ISSUE_RULES, VEHICLE_BRANDS, VEHICLE_MODELS


def _lookup_key(value: str) -> str:
    return " ".join(value.split()).casefold()


def _code_lookup(
    codes: Mapping[str, tuple[str, ...]],
) -> dict[str, str]:
    return {
        alias: code
        for code, names in codes.items()
        for alias in (code, code.replace("_", " "), code.replace("_", "-"), *names)
    }


_SERVICE_NAMES = {
    "towing": ("эвакуатор", "эвакуация", "эвакуация тс", "эвакуация автомобиля"),
    "roadside_assistance": ("техпомощь", "техническая помощь", "помощь на дороге"),
    "jump_start": ("прикурить", "прикурить машину", "прикурить автомобиль", "прикуривание"),
    "vehicle_unlock": ("вскрытие автомобиля", "вскрыть автомобиль", "открыть машину"),
    "engine_start": ("запуск автомобиля", "запуск двигателя", "запустить двигатель"),
    "wheel_change": ("замена колеса", "заменить колесо"),
    "other_technical": ("прочие технические услуги",),
}
_ISSUE_NAMES = {
    "accident": ("дтп", "авария", "столкновение"),
    "battery": ("сел аккумулятор", "разрядился аккумулятор", "разряженный аккумулятор", "аккумулятор сел"),
    "flat_tire": ("прокол", "прокол колеса", "пробил колесо", "спустило колесо", "спущенная шина"),
    "lockout": ("ключи остались внутри", "ключи остались в салоне", "дверь захлопнулась"),
    "fuel": ("закончилось топливо", "закончился бензин", "кончилось топливо"),
}
_EQUIPMENT_CODES = _code_lookup({"wheel_dollies": ("подкатные тележки",)})
_MODEL_NAMES = {
    brand: {_lookup_key(model): model for model in models}
    for brand, models in VEHICLE_MODELS.items()
}
_TEXT_LOOKUPS = {
    "service_type": _code_lookup({code: _SERVICE_NAMES.get(code, ()) for code in get_args(ServiceType)}),
    "issue_type": _code_lookup({code: _ISSUE_NAMES.get(code, ()) for code in ISSUE_RULES}),
    "city": {
        **{_lookup_key(city): city for city in CITIES},
        "спб": "Санкт-Петербург",
        "санкт петербург": "Санкт-Петербург",
        "санкт - петербург": "Санкт-Петербург",
    },
    "vehicle_brand": {
        **{_lookup_key(brand): brand for brand in VEHICLE_BRANDS.values()},
        # The Mock also uses a manufacturer and a model family as extraction cues.
        **{alias: brand for alias, brand in VEHICLE_BRANDS.items() if alias not in {"ваз", "газель"}},
    },
    "vehicle_category": {},
}
_TRIMMED_FIELDS = (
    "issue_description", "location_address", "destination_address", "vehicle_license_plate", "vehicle_vin",
)
_CONDITION_FIELDS = ExecutionConditions.model_fields.keys()
_VEHICLE_YEAR = TypeAdapter(PostgresInteger)


@dataclass(frozen=True)
class NormalizationResult:
    original_values: dict[str, Any] = field(repr=False)
    values: dict[str, Any] = field(repr=False)
    unmapped_paths: tuple[str, ...]
    unsupported_paths: tuple[str, ...]


def normalize_request_fields(fields: Mapping[str, Any]) -> NormalizationResult:
    """Return independent snapshots. Missing fields and explicit nulls stay distinct."""
    original_values = deepcopy(dict(fields))
    values = deepcopy(original_values)
    unmapped: list[str] = []
    unsupported: list[str] = []

    def normalize_text(name: str, aliases: Mapping[str, str]) -> None:
        value = values.get(name)
        if value is None:
            return
        if not isinstance(value, str):
            unsupported.append(name)
            return
        trimmed = value.strip()
        canonical = aliases.get(_lookup_key(trimmed))
        if trimmed and canonical is None:
            unmapped.append(name)
            if name in {"service_type", "issue_type"}:
                return
        values[name] = canonical if canonical is not None else trimmed

    for name, aliases in _TEXT_LOOKUPS.items():
        normalize_text(name, aliases)
    brand = values.get("vehicle_brand")
    model_names = _MODEL_NAMES.get(brand, {}) if isinstance(brand, str) else {}
    normalize_text("vehicle_model", model_names)

    for name in _TRIMMED_FIELDS:
        value = values.get(name)
        if isinstance(value, str):
            values[name] = value.strip()
        elif value is not None:
            unsupported.append(name)

    year = values.get("vehicle_year")
    if year is not None:
        try:
            _VEHICLE_YEAR.validate_python(year)
        except ValidationError:
            unsupported.append("vehicle_year")

    equipment = values.get("equipment_requirements")
    if isinstance(equipment, list):
        for index, item in enumerate(equipment):
            path = f"equipment_requirements.{index}"
            if not isinstance(item, str) or not item.strip():
                unsupported.append(path)
            elif code := _EQUIPMENT_CODES.get(_lookup_key(item)):
                equipment[index] = code
            else:
                unmapped.append(path)
    elif equipment is not None:
        unsupported.append("equipment_requirements")

    conditions = values.get("execution_conditions")
    if isinstance(conditions, dict):
        if conditions.keys() - _CONDITION_FIELDS:
            unsupported.append("execution_conditions")
        for name in _CONDITION_FIELDS:
            value = conditions.get(name)
            if value is None:
                continue
            if name == "details" and isinstance(value, str):
                conditions[name] = value.strip()
            elif name == "details" or not isinstance(value, bool):
                unsupported.append(f"execution_conditions.{name}")
    elif conditions is not None:
        unsupported.append("execution_conditions")

    return NormalizationResult(original_values, values, tuple(sorted(unmapped)), tuple(sorted(unsupported)))


def normalize_nlp_fields(result: NLPResult) -> NormalizationResult:
    """Normalize the extracted fields while the caller retains the evidence in NLPResult."""
    return normalize_request_fields(result.fields.model_dump(exclude_unset=True))
