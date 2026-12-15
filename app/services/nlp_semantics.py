"""Find contradictions in a small set of explicit, grounded NLP statements."""

import re

from schemas.nlp import CONDITION_PATHS, NLPResult
from services.nlp_text import minimize_nlp_text, normalized_evidence
from services.request_normalization import normalize_request_fields

_WHEELS = "execution_conditions.wheels_locked"
_ACCESS = "execution_conditions.access_restricted"
_CHECKED_FIELDS = frozenset({"city", "vehicle_year", "service_type", _WHEELS, _ACCESS})
_STATEMENT_BOUNDARY = re.compile(r"[.!?;\r\n]+")
_YEAR = re.compile(r"(?:авто|автомобиль) ([1-9][0-9]{3}) года(?: выпуска)?|год выпуска: ([1-9][0-9]{3})")
_CITY_LABEL = re.compile(r"Город[А-ЯЁ][\w-]*")
_CONDITIONS = {
    _WHEELS: {"колеса заблокированы": True, "колеса не заблокированы": False, "колеса свободны": False},
    _ACCESS: {"доступ ограничен": True, "доступ не ограничен": False, "подъезд открыт": False},
}


def _known_label(path: str, phrase: str) -> str | None:
    normalized = normalize_request_fields({path: normalized_evidence(phrase)[0].strip()})
    if path in normalized.unmapped_paths:
        return None
    return normalized.values[path] or None


def _city_label(phrase: str) -> tuple[str, str] | None:
    # Use the maintained aliases. An open city label with an explicit "Город" prefix
    # can only be compared with another label in that same form.
    if known := _known_label("city", phrase):
        return "canonical", known
    if _CITY_LABEL.fullmatch(phrase):
        return "prefixed", normalized_evidence(phrase)[0]
    return None


def _statement_value(path: str, statement: str) -> object:
    if path == "city":
        return _city_label(statement)
    phrase = normalized_evidence(statement)[0]
    if path == "vehicle_year":
        if match := _YEAR.fullmatch(phrase):
            return int(match[1] or match[2])
    if path == "service_type":
        return _known_label(path, phrase.removeprefix("нужен ").removeprefix("нужна "))
    if path in _CONDITIONS:
        return _CONDITIONS[path].get(phrase)
    return None


def contradicted_nlp_paths(result: NLPResult, raw_text: str | None) -> frozenset[str]:
    """A missing match, incompatible label form or competing statement is undecidable."""
    if not raw_text or not result.evidence.keys() & _CHECKED_FIELDS:
        return frozenset()
    prepared = minimize_nlp_text(raw_text)
    statements = [part.strip() for part in _STATEMENT_BOUNDARY.split(prepared)]
    fields = result.fields.model_dump(exclude_none=True)
    contradicted = set()
    for path in result.evidence.keys() & _CHECKED_FIELDS:
        quote = result.evidence[path].strip()
        if quote not in statements:
            continue
        observed = _statement_value(path, quote)
        if observed is None:
            continue
        if path == "city":
            # A bare name later in the message may belong to a prior trip or destination.
            if quote != statements[0]:
                continue
            candidate = _city_label(fields[path])
            if candidate is None or candidate[0] != observed[0]:
                continue
        elif path in CONDITION_PATHS:
            candidate = fields["execution_conditions"][path.partition(".")[2]]
        else:
            candidate = fields[path]
        if candidate == observed:
            continue
        alternatives = {_statement_value(path, statement) for statement in statements}
        if alternatives - {observed, None}:
            continue
        contradicted.add(path)
    return frozenset(contradicted)


def without_contradicted_facts(result: NLPResult, paths: frozenset[str]) -> NLPResult:
    if not paths:
        return result
    data = result.model_dump(exclude_unset=True)
    fields = data["fields"]
    for path in paths:
        data["evidence"].pop(path)
        root, _, leaf = path.partition(".")
        if leaf:
            conditions = fields[root]
            conditions.pop(leaf)
            if not conditions:
                fields.pop(root)
        else:
            fields.pop(root)
    return NLPResult.model_validate(data)
