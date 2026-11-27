"""Детерминированное извлечение ограниченным набором правил для демо."""

from __future__ import annotations

import re
from collections.abc import Mapping

from schemas.nlp import NLPResult
from schemas.request import ParsedRequestData
from services.nlp import validate_nlp_result

# --- Справочники для извлечения ---

CITIES = [
    "Москва", "Санкт-Петербург", "Казань", "Новосибирск",
    "Екатеринбург", "Нижний Новгород", "Самара", "Ростов-на-Дону",
    "Челябинск", "Уфа", "Воронеж", "Краснодар", "Тюмень",
]

VEHICLE_BRANDS = {
    "toyota": "Toyota", "тойота": "Toyota",
    "bmw": "BMW", "бмв": "BMW",
    "lada": "Lada", "лада": "Lada", "ваз": "Lada",
    "kia": "Kia", "киа": "Kia",
    "hyundai": "Hyundai", "хёндай": "Hyundai", "хендай": "Hyundai",
    "volkswagen": "Volkswagen", "фольксваген": "Volkswagen",
    "mercedes": "Mercedes", "мерседес": "Mercedes",
    "audi": "Audi", "ауди": "Audi",
    "skoda": "Skoda", "шкода": "Skoda",
    "renault": "Renault", "рено": "Renault",
    "nissan": "Nissan", "ниссан": "Nissan",
    "mazda": "Mazda", "мазда": "Mazda",
    "honda": "Honda", "хонда": "Honda",
    "уаз": "УАЗ",
    "газ": "ГАЗ", "газель": "ГАЗ",
}

VEHICLE_MODELS = {
    "Toyota": ("Camry", "Corolla", "RAV4"),
    "BMW": ("520d", "X3", "X5"),
    "Lada": ("Vesta", "Granta", "Niva"),
    "Kia": ("Rio", "Sportage"),
    "Hyundai": ("Solaris", "Creta", "Tucson"),
    "Volkswagen": ("Tiguan", "Polo"),
    "Mercedes": ("Sprinter",),
    "Skoda": ("Octavia", "Rapid"),
    "Renault": ("Duster", "Logan"),
    "Nissan": ("Qashqai", "X-Trail"),
}

REQUEST = r"(?:нуж(?:ен|на|но|ны)|требуется|прошу|надо|необходимо)\s+(?:срочно\s+)?"
SERVICE_RULES = {
    "towing": REQUEST + r"(?:эвакуатора?|эвакуаци[яю]|эвакуировать)|(?:вызовите|пришлите)\s+эвакуатор",
    "roadside_assistance": REQUEST + r"техническ(?:ая|ую)\s+помощь",
    "jump_start": REQUEST + r"прикурить(?:\s+(?:машину|автомобиль))?",
    "vehicle_unlock": REQUEST + r"(?:вскрыть|открыть)\s+(?:машину|автомобиль)",
    "engine_start": REQUEST + r"(?:запустить|завести)\s+(?:двигатель|машину|автомобиль)",
    "wheel_change": REQUEST + r"(?:заменить\s+колесо|замен[ау]\s+колеса)",
    "other_technical": REQUEST + r"прочи[ея]\s+технически[ея]\s+услуг[аи]",
}
ISSUE_RULES = {
    "accident": r"ДТП|авари(?:я|и|ю)|столкновени(?:е|я)|врезал(?:ся|ась)",
    "battery": r"(?:сел|разрядился)\s+аккумулятор|аккумулятор\s+(?:сел|разрядился)",
    "flat_tire": r"прокол(?:а|ом)?|(?:пробил[аи]?|спустило)\s+колесо|спустила\s+шина",
    "lockout": r"ключи\s+остались\s+(?:в\s+салоне|внутри)|дверь\s+захлопнулась",
    "fuel": r"(?:кончился|закончился)\s+бензин|(?:кончилось|закончилось)\s+топливо",
}
WHEEL_RULES = {
    True: r"кол[её]са\s+заблокированы|заблокированы\s+кол[её]са",
    False: (
        r"кол[её]са\s+(?:не\s+заблокированы|свободны|свободно\s+(?:вращаются|крутятся)"
        r"|(?:вращаются|крутятся)\s+свободно)"
        r"|блокировки\s+кол[её]с\s+нет|нет\s+блокировки\s+кол[её]с"
    ),
}
ACCESS_RULES = {
    True: r"доступ\s+ограничен|подъезд\s+перекрыт",
    False: r"доступ\s+(?:не\s+ограничен|свободен)|подъезд\s+свободен",
}
EQUIPMENT_RULES = {
    True: REQUEST + r"подкатные\s+тележки|эвакуатор\s+с\s+подкатными\s+тележками",
    False: (
        r"специальных\s+требований\s+(?:к\s+технике\s+)?нет"
        r"|специальная\s+техника\s+не\s+требуется"
    ),
}
NEGATED_PREFIX = re.compile(rf"\b(?:не|без)\s+(?:{REQUEST})?$", re.IGNORECASE)
NEGATED_SUFFIX = re.compile(r"^\s+(?:не\s+был[оаи]?|нет)\b", re.IGNORECASE)


def alternatives(words: tuple[str, ...]) -> str:
    return "|".join(re.escape(word) for word in words)


CITY_RULES = {city: re.escape(city) for city in CITIES}
CITY_RULES["Москва"] = r"Москва|Москве|Москву"
CITY_RULES["Санкт-Петербург"] = r"Санкт-Петербург(?:е|а)?|СПб"
BRAND_RULES = {
    brand: alternatives(tuple(alias for alias, canonical in VEHICLE_BRANDS.items() if canonical == brand))
    for brand in dict.fromkeys(VEHICLE_BRANDS.values())
}


def find_fact[T](text: str, rules: Mapping[T, str]) -> tuple[T, re.Match[str]] | None:
    """Возвращает факт, если правила поддерживают ровно одно значение."""
    facts = {}
    for value, pattern in rules.items():
        for match in re.finditer(rf"(?<!\w)(?:{pattern})(?!\w)", text, re.IGNORECASE):
            if NEGATED_PREFIX.search(text[:match.start()]) or NEGATED_SUFFIX.match(text[match.end():]):
                continue
            facts[value] = match
            break
    return next(iter(facts.items())) if len(facts) == 1 else None


def extract_locally(prepared_text: str, input_revision: int) -> NLPResult:
    fields: dict[str, object] = {}
    evidence: dict[str, str] = {}
    for field, rules in (
        ("service_type", SERVICE_RULES), ("issue_type", ISSUE_RULES), ("city", CITY_RULES),
    ):
        if fact := find_fact(prepared_text, rules):
            value, match = fact
            fields[field] = value
            evidence[field] = match.group()
    if "issue_type" in fields:
        fields["issue_description"] = evidence["issue_description"] = evidence["issue_type"]

    if fact := find_fact(prepared_text, BRAND_RULES):
        brand, match = fact
        fields["vehicle_brand"] = brand
        evidence["vehicle_brand"] = match.group()
        models = VEHICLE_MODELS.get(brand, ())
        if models and (model := re.match(
            rf"[ \t]+({alternatives(models)})(?!\w)", prepared_text[match.end():], re.IGNORECASE,
        )):
            fields["vehicle_model"] = model.group(1)
            evidence["vehicle_model"] = prepared_text[match.start():match.end() + model.end()]

    conditions = {}
    for field, rules in (("wheels_locked", WHEEL_RULES), ("access_restricted", ACCESS_RULES)):
        if fact := find_fact(prepared_text, rules):
            conditions[field], match = fact
            evidence[f"execution_conditions.{field}"] = match.group()
    if conditions:
        fields["execution_conditions"] = conditions

    if fact := find_fact(prepared_text, EQUIPMENT_RULES):
        required, match = fact
        fields["equipment_requirements"] = ["wheel_dollies"] if required else []
        evidence["equipment_requirements"] = match.group()

    return validate_nlp_result(
        {
            "schema_version": 1, "provider": "mock", "input_revision": input_revision,
            "fields": fields, "evidence": evidence, "ai_confidence_score": None,
        },
        prepared_text,
    )


class MockNLPAdapter:
    """Локальный адаптер с тем же интерфейсом, что и будущий провайдер."""

    async def extract(self, prepared_text: str, input_revision: int) -> NLPResult:
        return extract_locally(prepared_text, input_revision)


def parse_request_text(raw_text: str) -> tuple[ParsedRequestData, float | None]:
    """Проецирует общий результат в прежний формат, используемый /parse."""
    result = extract_locally(raw_text, input_revision=1)
    fields = result.fields
    urgency = find_fact(raw_text, {"urgent": r"срочно|немедленно|поскорее", "normal": r"не\s+срочно"})
    parsed = ParsedRequestData(
        city=fields.city,
        vehicle_brand=fields.vehicle_brand,
        vehicle_model=fields.vehicle_model,
        issue_type=fields.issue_type,
        issue_details=fields.issue_description,
        urgency_level=urgency[0] if urgency else None,
        additional_services=[
            value for value, pattern in (
                ("replacement_vehicle", r"подменн(?:ый|ую)\s+(?:автомобиль|машину)"),
                ("taxi", r"такси"),
                ("storage", r"хранени[ея]"),
            )
            if find_fact(raw_text, {value: pattern})
        ],
    )
    return parsed, result.ai_confidence_score
