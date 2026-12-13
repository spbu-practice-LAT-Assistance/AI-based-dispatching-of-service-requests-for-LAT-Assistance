"""Минимизация текста перед отправкой внешнему NLP."""

import re
import unicodedata

REDACTION = "[СКРЫТО]"
REDACTION_MARKER = re.compile(re.escape(REDACTION), re.IGNORECASE)

REDACTIONS = (
    ("secret", re.compile(
        r"""\b(?:authorization|(?:api|access|auth)[_ -]?(?:key|token)|token|bearer|password|secret|"""
        r"""токен|пароль|секрет|ключ\s+(?:API|авторизации))(?:\s*[:=]\s*|\s+)"""
        r"""(?:(?:basic|bearer)\s+)?(?:"[^"\r\n]+"|'[^'\r\n]+'|[^\s,;]+)""",
        re.IGNORECASE,
    )),
    ("token", re.compile(r"(?<![\w-])(?:eyJ[\w-]+\.[\w-]+\.[\w-]+|sk-[\w-]{12,}|gh[pousr]_[\w-]{12,})(?![\w-])")),
    ("email", re.compile(r"[\w.%+\-]+@[\w.\-]+\.[a-zа-яё]{2,}", re.IGNORECASE)),
    # A single line wrap between a parenthesized area code and the 3–4 digit groups.
    ("phone", re.compile(r"(?<!\w)\+\d{1,3}[ \t]?\(\d{3}\)[ \t]?\r?\n[ \t]{0,2}\d{3}[-‑]\d{4}(?!\w)")),
    ("phone", re.compile(r"\b(?:тел(?:ефон)?\.?|моб(?:ильный)?\.?|phone|tel)\s*[:=]?\s*(?:\+?\d|\(\d)(?:[ .()‑\-]*\d){6,14}(?!\w)", re.IGNORECASE)),
    ("phone", re.compile(r"(?<!\w)(?:\+?\d|\(\d)(?:[ .()‑\-]*\d){9,14}(?!\w)")),
    ("vin", re.compile(r"(?<!\w)(?=[A-HJ-NPR-Z0-9]{0,16}[0-9])[A-HJ-NPR-Z0-9]{17}(?!\w)", re.IGNORECASE)),
    ("license_plate", re.compile(r"(?<!\w)[АВЕКМНОРСТУХABEKMHOPCTYX] ?\d{3} ?[АВЕКМНОРСТУХABEKMHOPCTYX]{2} ?\d{2,3}(?!\w)", re.IGNORECASE)),
    (None, re.compile(
        r"(?P<vin>\bVIN\s*[:=]\s*[^;\r\n]+)"
        r"|(?P<license_plate>\b(?:госномер|гос\.\s*номер|регистрационный\s+номер)\s*[:=]\s*[^;\r\n]+)"
        r"|(?P<address>\b(?:адрес(?:\s+(?:подачи|назначения))?|место\s+(?:подачи|назначения))\s*[:=]\s*[^;\r\n]+"
        r"|\b(?!(?:улица[ \t]+перекрыта|шоссе[ \t]+перекрыто)\.?[ \t]*\Z)"
        r"(?:улица\s+|ул\.\s*|проспект\s+|переулок\s+|шоссе\s+|набережная\s+|наб\.\s*)[^;\r\n]+)",
        re.IGNORECASE,
    )),
)


def minimize_nlp_text(text: str) -> str:
    """Маскирует очевидные идентификаторы без хранения таблицы замен."""
    for _, pattern in REDACTIONS:
        text = pattern.sub(REDACTION, text)
    return text


def contains_sensitive_nlp_text(value: object) -> bool:
    """Проверяет строки в JSON-совместимых данных без изменения значений."""
    return sensitive_nlp_text_category(value) is not None


def sensitive_nlp_text_category(value: object) -> str | None:
    """Возвращает категорию первого срабатывания без совпавшего текста."""
    if isinstance(value, str):
        if REDACTION_MARKER.search(value):
            return "redaction_marker"
        for category, pattern in REDACTIONS:
            if match := pattern.search(value):
                return category or match.lastgroup
    if isinstance(value, (dict, list)):
        items = value.values() if isinstance(value, dict) else value
        for item in items:
            if category := sensitive_nlp_text_category(item):
                return category
    return None


def unmasked_segments(text: str) -> list[str]:
    """Возвращает непрерывные части текста между маркерами маскировки."""
    return REDACTION_MARKER.split(text)


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFC", text).lower().replace("ё", "е")


def normalized_evidence(text: str) -> tuple[str, dict[int, int]]:
    """Сопоставляет границы нормализованных фрагментов границам исходного текста."""
    pieces = []
    boundaries = {0: 0}
    start = offset = 0
    while start < len(text):
        end = start + 1
        if text[start].isspace():
            while end < len(text) and text[end].isspace():
                end += 1
            piece = " "
        else:
            while end < len(text) and not text[end].isspace():
                char = text[end]
                if not unicodedata.combining(char) and _normalize(text[start:end + 1]) == (
                    _normalize(text[start:end]) + _normalize(char)
                ):
                    break
                end += 1
            piece = _normalize(text[start:end])
        pieces.append(piece)
        offset += len(piece)
        boundaries[offset] = end
        start = end
    return "".join(pieces), boundaries
