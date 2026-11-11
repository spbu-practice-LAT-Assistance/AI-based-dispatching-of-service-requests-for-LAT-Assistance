"""Mock NLP-сервис, имитирующий GigaChat для парсинга заявок.

В продакшене здесь будет вызов GigaChat API с JSON Schema mode.
Пока — простое извлечение полей по ключевым словам.
"""

from __future__ import annotations

import random
import re

from schemas.request import ParsedRequestData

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

ISSUE_KEYWORDS: dict[str, list[str]] = {
    "towing": ["эвакуатор", "эвакуация", "увезти", "забрать машину", "не едет"],
    "flat_tire": ["колесо", "шина", "прокол", "пробил", "спустило"],
    "battery": ["аккумулятор", "не заводится", "стартер", "сел аккум", "прикурить"],
    "lockout": ["ключ", "замок", "закрыл", "заблокировал", "не открывается"],
    "fuel": ["бензин", "топливо", "дизель", "солярка", "кончился бензин"],
    "accident": ["дтп", "авария", "столкновение", "врезался", "удар"],
}


def parse_request_text(raw_text: str) -> tuple[ParsedRequestData, float]:
    """Имитация NLP-парсинга текста заявки.

    Returns:
        Кортеж (ParsedRequestData, confidence_score).
    """
    text_lower = raw_text.lower()

    # Город
    city = None
    for c in CITIES:
        if c.lower() in text_lower:
            city = c
            break

    # Марка авто
    vehicle_brand = None
    for keyword, brand in VEHICLE_BRANDS.items():
        if keyword in text_lower:
            vehicle_brand = brand
            break

    # Модель авто — пытаемся найти слово после марки
    vehicle_model = None
    if vehicle_brand:
        pattern = re.compile(
            rf"{re.escape(vehicle_brand)}\s+(\w+)",
            re.IGNORECASE,
        )
        match = pattern.search(raw_text)
        if match:
            candidate = match.group(1)
            # Фильтруем служебные слова
            if len(candidate) > 1 and candidate.lower() not in {"на", "в", "и", "с", "у"}:
                vehicle_model = candidate

    # Тип проблемы
    issue_type = None
    issue_details = None
    for itype, keywords in ISSUE_KEYWORDS.items():
        for kw in keywords:
            if kw in text_lower:
                issue_type = itype
                # Извлекаем предложение с ключевым словом как details
                for sentence in raw_text.replace(".", "!").replace("?", "!").split("!"):
                    if kw in sentence.lower():
                        issue_details = sentence.strip()
                        break
                break
        if issue_type:
            break

    # Уровень срочности по ключевым словам
    urgency_level = "normal"
    urgent_words = ["срочно", "быстрее", "скорее", "немедленно", "дтп", "авария", "критич"]
    for w in urgent_words:
        if w in text_lower:
            urgency_level = "urgent"
            break

    # Дополнительные услуги
    additional_services: list[str] = []
    if "подменный" in text_lower or "подменн" in text_lower:
        additional_services.append("replacement_vehicle")
    if "такси" in text_lower:
        additional_services.append("taxi")
    if "хранени" in text_lower or "стоянк" in text_lower:
        additional_services.append("storage")

    # Confidence зависит от количества распознанных полей
    fields_found = sum(1 for v in [city, vehicle_brand, issue_type] if v is not None)
    confidence = round(0.60 + fields_found * 0.12 + random.uniform(0, 0.06), 2)
    confidence = min(confidence, 0.98)

    parsed = ParsedRequestData(
        city=city,
        vehicle_brand=vehicle_brand,
        vehicle_model=vehicle_model,
        issue_type=issue_type,
        issue_details=issue_details,
        urgency_level=urgency_level,
        additional_services=additional_services,
    )

    return parsed, confidence
