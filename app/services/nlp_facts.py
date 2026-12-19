"""Explicit city and loading statements shared by intake, Mock and readiness."""

import re
from collections.abc import Iterator
from dataclasses import dataclass

from services.nlp_text import REDACTION_MARKER

# Only complete names. Never infer a city from an address, a default or a partial stem.
_CITY_FORMS = {
    "Санкт-Петербург": ("Санкт-Петербурге", "Санкт-Петербурга", "Санкт-Петербургу", "СПб",
                        "Петербург", "Петербурге", "Петербурга", "Петербургу", "Питер", "Питере", "Питера", "Питеру"),
    "Москва": ("Москве", "Москву", "Москвы"),
    "Казань": ("Казани",),
    "Нижний Новгород": ("Нижнем Новгороде", "Нижнего Новгорода", "Нижнему Новгороду"),
    "Ростов-на-Дону": ("Ростове-на-Дону", "Ростова-на-Дону", "Ростову-на-Дону"),
    **{name: (name[:-1] + "е", name[:-1] + "ы", name[:-1] + "у") for name in (
        "Самара", "Тула", "Пенза", "Кострома", "Вологда",
    )},
    "Калуга": ("Калуге", "Калуги", "Калугу"),
    "Уфа": ("Уфе", "Уфы", "Уфу"),
    "Тюмень": ("Тюмени",),
    "Пермь": ("Перми",),
    "Рязань": ("Рязани",),
    "Тверь": ("Твери",),
    "Тольятти": (),
    **{name: (name + "е", name + "а", name + "у") for name in (
        "Новосибирск", "Екатеринбург", "Челябинск", "Воронеж", "Краснодар", "Барнаул", "Курск",
    )},
}
CITIES = tuple(_CITY_FORMS)
CITY_ALIASES = {form.casefold(): city for city, forms in _CITY_FORMS.items() for form in (city, *forms)}
_CITY = re.compile(r"(?<!\w)(?:" + "|".join(
    re.escape(name).replace(r"\-", r"(?:[ \t]*[-‐‑–—][ \t]*|[ \t]+)").replace(r"\ ", r"\s+")
    for name in CITY_ALIASES
) + r")(?!\w)", re.I)
_UNCERTAIN = re.compile(
    r"\b(?:если|вдруг|возможно|наверное|вероятно|вроде|кажется|может быть|не знаю|не уверен[аы]?|"
    r"не сказал[аи]?|неизвестно|предположительно|не факт|нельзя сказать|сомневаюсь|не могу сказать|похоже|уточню|запиши|игнорируй)\b", re.I,
)
_NEGATED = re.compile(r"\b(?:не|без|нет|не\s+все|не\s+в|не\s+из|не\s+по)\s*$", re.I)
_PAST_OR_DESTINATION = re.compile(
    r"\b(?:вчера|раньше|сначала|ездил[аи]?|отвез\w*|достав\w*|вез[тиё]\w*|назначени\w*|куда)\b", re.I,
)


def city_key(value: str) -> str:
    name = " ".join(value.casefold().split())
    name = re.sub(r"^(?:(?:в|по|из) )?(?:(?:город[еу]? |г\.\s*))?", "", name)
    name = re.sub(r" *[-‐‑–—] *", "-", name)
    name = name.replace("санкт петербург", "санкт-петербург")
    return re.sub(r"^(ростов[аеу]?)[ -]на[ -]дону$", r"\1-на-дону", name)


def _asserted(match: re.Match[str], *, city: bool = False) -> bool:
    before = re.split(r"[.!?;\n]", match.string[max(0, match.start() - 256):match.start()])[-1]
    after = match.string[match.end():match.end() + 40]
    return not (
        _UNCERTAIN.search(before) or _NEGATED.search(before)
        or re.match(r"\s*(?:\?|ли\b|бы\b|нет\b|,?\s*(?:наверное|возможно|кажется)\b)", after, re.I)
        or (city and _PAST_OR_DESTINATION.search(before.rsplit(",", 1)[-1]))
    )


def has_alternative(match: re.Match[str]) -> bool:
    """A competing option can be outside the dictionary."""
    before = match.string[max(0, match.start() - 48):match.start()]
    after = match.string[match.end():match.end() + 48]
    return bool(
        re.search(r"\b(?:либо|или|то)\s+(?:в\s+)?$", before, re.I)
        or re.match(r"\s*,?\s*(?:или|либо|то)\s+", after, re.I)
    )


# The provider may supply a nominative outside CITY_ALIASES. Check its forms
# against the actual quote, never guess a nominative by stripping a suffix.
def _city_forms(name: str) -> set[str]:
    forms = {name}
    if name.endswith(("а", "я", "ь")):
        forms.update(name[:-1] + end for end in ("е", "и", "ы", "у", "ю"))
    elif name.endswith("й"):
        forms.add(name[:-1] + "е")
    else:
        forms.update(name + end for end in ("е", "а", "у"))
        if name.endswith("ок"):
            forms.add(name[:-2] + "ке")
    return forms


_PICKUP = re.compile(r"\b(?:автомобиль|машина|авто|тс|подач[аи]|забрать|сломал[аи]?сь|стои[тм])\b", re.I)
_OTHER_ROLE = re.compile(r"\b(?:клиент\w*|заказчи[кц]\w*|позвони\w*|звоню|получатель|сервис\w*|офис\w*)\b", re.I)
_CLAUSE = re.compile(r"[,;.!?\n]|\b(?:а|но|затем)\b", re.I)


def city_fact(text: str, name: str | None = None, quote: str = "") -> tuple[str, str] | None:
    candidates = [(m, CITY_ALIASES[city_key(m.group())]) for m in _CITY.finditer(text)]
    if name:
        name = CITY_ALIASES.get(city_key(name), name)
        if name not in CITIES and re.fullmatch(r"[А-ЯЁ][а-яё-]+(?: [А-ЯЁ][а-яё-]+)*", name):
            forms = "|".join(map(re.escape, sorted(_city_forms(name))))
            for match in re.finditer(rf"\b(?:{forms})\b", text, re.I):
                if match.group() in quote:
                    candidates.append((match, name))

    # A supported secondary name must not win merely because the pickup
    # itself is outside the catalogue.
    for location in re.finditer(
        r"(?i:\b(?:автомобиль|машина|авто|тс) (?:находится |стоит )?в (?:городе )?)([А-ЯЁ][а-яё-]+)", text,
    ):
        if not any(match.start() == location.start(1) for match, _ in candidates):
            return None

    pickups, other = {}, {}
    for match, city in candidates:
        before = _CLAUSE.split(text[:match.start()])[-1]
        after = _CLAUSE.split(text[match.end():], maxsplit=1)[0]
        if has_alternative(match):
            return None
        role = re.sub(r"\bдля (?:клиента|заказчика)\b", "", before + " " + after, flags=re.I)
        if not _asserted(match, city=True) or _OTHER_ROLE.search(role):
            continue
        if re.search(r"\b(?:до|везти|перевезти|направление|в сторону)\s*$", before, re.I):
            continue
        if re.match(r"\s*(?:(?:нужно|надо)\s+)?(?:отвез|достав|везти|перевез)", after, re.I):
            continue
        target = pickups if _PICKUP.search(before + " " + after) else other
        if city not in CITIES and not re.search(r"\b(?:в|по|город[еу]?|г\.)\s*$", text[:match.start()], re.I):
            continue
        evidence = quote if city == name and match.group() in quote else match.group()
        target[city] = evidence

    choices = pickups or other
    if len(choices) == 1:
        return next(iter(choices.items()))
    return None


# A single blocked wheel is sufficient. A single free wheel is insufficient.
_WHEELS = {
    True: (
        r"(?:колеса|колесо)\s+(?:заблокирован[ыо]|заклинило|не\s+(?:крутятся|крутится|вращаются|вращается))"
        r"|одно заклинило|заблокирован[ыо]\s+колес[ао]|заблокировано\s+одно\s+колесо|заклинило\s+колес[ао]|на\s+заблокированных\s+колесах"
    ),
    False: (
        r"(?:(?:передние\s+и\s+задние|задние\s+и\s+передние)\s+)?колеса\s+(?:не\s+(?:заблокированы|заклинило|зажаты)|свободно\s+(?:вращаются|крутятся)"
        r"|(?:вращаются|крутятся|катятся)\s+(?:свободно|без помех)|свободные?)"
        r"|блокировки\s+колес\s+нет|нет\s+блокировки\s+колес|ни\s+одно\s+колесо\s+не\s+заблокировано"
        r"|все\s+колеса\s+(?:крутятся|вращаются|катятся)(?!\s+с\s+трудом)"
    ),
}
_ACCESS_NOUN = r"(?:габаритный\s+)?(?:доступ|под[ъь]?езд|проезд|въезд)(?:\s+к\s+(?:машине|авто)|\s+для\s+платформы)?\s+"
_HEIGHT_LIMIT = r"высот(?:ой|а|е)\s+(?:не более|до|менее)\s*\d+(?:[.,]\d+)?\s*м(?:етр[аов]*)?"
_HEIGHT = r"(?:ограничени(?:е|ем|ю|я)\s+(?:по\s+)?высот[ые]|ограниченн(?:ая|ой)\s+высот(?:а|ы|ой)|низкий\s+потолок)"
_ACCESS = {
    True: (
        _ACCESS_NOUN + r"(?:ограничен|затруднен|перекрыт|невозможен|закрыт)"
        r"|под[ъь]?ехать\s+(?:невозможно|нельзя|трудно|сложно)|(?:нельзя|невозможно|не\s+сможет)\s+под[ъь]?ехать"
        r"|эвакуатор (?:туда )?не (?:проедет|пройдет|войдет)|ворота\s+закрыты|высота\s+(?:проезда|въезда)\s+ограничена|" + _HEIGHT + "|" + _HEIGHT_LIMIT
    ),
    False: (
        _ACCESS_NOUN + r"(?:(?:ничем\s+)?не\s+(?:ограничен|затруднен|перекрыт)|свобод(?:ен|ный)(?:\s+для эвакуатора)?|открыт(?:ый)?"
        r"|без\s+(?:ограничений|препятствий))|под[ъь]?ехать\s+можно|(?:можно|сможет)\s+(?:свободно\s+)?под[ъь]?ехать"
        r"|эвакуатор (?:проедет|подъедет) (?:беспрепятственно|без помех|без проблем|свободно)"
        r"|препятствий\s+для\s+под[ъь]?езда\s+нет|нет\s+препятствий\s+для\s+под[ъь]?езда"
    ),
}
_SPECIAL = (
    r"(?:нуж(?:на|ен|но|ны)|требу(?:ется|ются))\s+(?:манипулятор|кран|лебедка|спецтехника|спецоборудование"
    r"|специальная\s+техника|специальное\s+оборудование)"
    r"|(?:нужна|требуется) низкопрофильная платформа|эвакуатор\s+с\s+(?:манипулятором|лебедкой)"
    r"|(?:манипулятор|кран|лебедка|спецтехника|спецоборудование)\s+(?:нужен|нужна|требуется)"
)
_OBSTACLE = (
    r"(?:есть|имеются|имеется)\s+(?:препятстви[ея]|помех[аи]|ограничения)"
    r"|(?:неясно|непонятно)\s+как\s+(?:грузить|подъехать)|проблемы\s+с\s+погрузкой"
    r"|(?:высокий\s+порог|узкий\s+(?:проезд|въезд)|шлагбаум\s+закрыт|машина\s+в\s+кювете)"
    r"|зажат[ао]? между|узк(?:ом|ий) гараж[е]?|погрузка\s+(?:затруднена|невозможна)|(?:въезд|ворота|проезд)\s+высотой\s+\d+(?:[.,]\d+)?\s*м"
)

_DOLLIES = (
    r"(?:нужны|требуются|согласовали|прошу)\s+(?:подкатные\s+)?тележки|эвакуатор\s+с\s+подкатными\s+тележками"
    r"|подкатные\s+тележки\s+(?:нужны|требуются|согласованы)"
)
_NO_EQUIPMENT = r"специальных требований (?:к технике )?нет|специальная техника не требуется"
_EQUIPMENT = re.compile(r"\b(?:тележ\w*|(?:низкопрофильн\w*\s+)?платформ\w*|манипулятор\w*|лебедк\w*|кран\w*|спецтехник\w*|(?:спец)?оборудовани\w*)\b", re.I)
_NEUTRAL = (
    r"(?:водитель\s+)?жд[еу]т?(?: у (?:ворот|машины|въезда))?|позвоните (?:заранее|по приезде)"
    r"|(?:препятствий|ограничений|помех) нет|без (?:препятствий|ограничений)|погрузка обычная"
    r"|(?:манипулятор|кран|лебедка|тележки|подкатные тележки|спецтехника) не (?:нужны?|нужна|нужен|требуется|требуются)"
    r"|не нужны (?:подкатные )?тележки|водитель на месте|нужен обычный эвакуатор"
    r"|отсутствуют ограничения(?: по высоте)?|нет (?:ограничений|препятствий)(?: по высоте)?|ограничений по высоте нет"
)
_PARTIAL = re.compile(r"\b(?:передние|задние|два|три|некоторые|только|не все|лишь|кроме|кроме как|только для|\d)\s+$", re.I)
_QUALIFIER = re.compile(
    r"^(?:[\s,–—-]*|[.;]\s*но\s+)(?:(?:но|а|и)\s+)?(?:только|после|до|если|кроме|при|лишь|пока|для|когда|"
    r"с трудом|частично|за исключением|не все|не всегда|вроде|наверное|возможно|при условии)\b", re.I,
)
_TOPICS = {
    "wheels_locked": re.compile(r"\b(?:колес\w*|заклини\w*|блокировк\w*)\b", re.I),
    "access_restricted": re.compile(r"\b(?:доступ\w*|под[ъь]?е\w*|проезд\w*|въезд\w*|эвакуатор\w*|ворот\w*|арк[аиу]|гараж\w*|проехать|проедет)\b", re.I),
}


# Unparsed loading language in a general message needs a review. The terms
# only mark the topic and never imply a boolean value or an equipment code.
_LOADING_CONTEXT = re.compile(
    r"\b(?:под[ъь]?езд|въезд|проезд|ворота|погрузк[аиу]|высот[аыу]|габарит\w*|арко[йю]|"
    r"под[ъь]?ехать|проехать|(?:только|лишь) (?:передние|задние)|заклинило|не вращается)\b", re.I,
)


def _matches(text: str, pattern: str) -> Iterator[re.Match[str]]:
    # ё/е replacement keeps indices and therefore the exact original evidence.
    return re.finditer(r"\b(?:" + pattern + r")\b", text.replace("ё", "е").replace("Ё", "Е"), re.I)


@dataclass(frozen=True)
class LoadingFacts:
    flags: dict[str, bool]
    quotes: dict[str, str]
    conflicts: set[str]
    obstacle: str | None
    special: str | None
    dollies: str | None
    no_equipment: str | None
    unexplained: bool
    unresolved: bool


def loading_facts(text: str) -> LoadingFacts:
    flags, quotes, conflicts = {}, {}, set()
    remaining = list(text)
    ends = {}

    def consume(match: re.Match[str]) -> str:
        remaining[match.start():match.end()] = " " * len(match.group())
        return text[match.start():match.end()]

    for neutral in _matches(text, _NEUTRAL):
        if _asserted(neutral):
            consume(neutral)
    for name, rules in (("wheels_locked", _WHEELS), ("access_restricted", _ACCESS)):
        found = {}
        for value, pattern in rules.items():
            for match in _matches(text, pattern):
                if not any(char.strip() for char in remaining[match.start():match.end()]):
                    continue
                before = text[max(0, match.start() - 128):match.start()]
                after = text[match.end():match.end() + 100]
                if match.group().casefold() == "одно заклинило" and not re.search(
                    r"\bкол[её]с\w*[^.!?;]*$", before, re.I,
                ):
                    continue
                qualified = (
                    _QUALIFIER.match(after)
                    or (name == "wheels_locked" and _PARTIAL.search(before))
                    or re.search(r"\b(?:только|лишь|кроме|(?:до|после)\s+\d)\s*[^,.;!?]{0,40}$", before, re.I)
                )
                if not _asserted(match) or (not value and qualified):
                    conflicts.add(name)
                    continue
                found[value] = consume(match)
                ends[name] = match.end()
        if len(found) > 1:
            conflicts.add(name)
        elif found:
            value, quote = found.popitem()
            # A specific restriction takes precedence over a qualified permission.
            if value:
                conflicts.discard(name)
            if name not in conflicts:
                flags[name], quotes[name] = value, quote

    def asserted(pattern: str) -> str | None:
        quotes = [consume(m) for m in _matches(text, pattern) if _asserted(m)]
        return next(iter(quotes), None)

    obstacle = asserted(_OBSTACLE)
    special = asserted(_SPECIAL)
    dollies = asserted(_DOLLIES)
    no_equipment = asserted(_NO_EQUIPMENT)
    residual = "".join(remaining)
    # Do not let a short permission override an unparsed exception. An
    # independently recognised second fact has already been consumed.
    for name in tuple(flags):
        end = ends[name]
        suffix = re.split(r"[.;!?\n]", residual[end:], maxsplit=1)[0]
        if flags[name] or not re.match(r"^[\s,–—-]*но\s+\w", suffix, re.I):
            continue
        # Separate wheel information from an access statement (and vice versa).
        other = "wheels_locked" if name == "access_restricted" else "access_restricted"
        normalized = suffix.casefold().replace("ё", "е")
        if _TOPICS[other].search(normalized) and not _TOPICS[name].search(normalized):
            continue
        if (obstacle and obstacle in text[end:]) or re.search(r"\bповрежден[оаы]?\b", normalized):
            continue
        conflicts.add(name)
        del flags[name], quotes[name]
    if dollies:
        extra = _EQUIPMENT.search(residual.casefold().replace("ё", "е"))
        if extra and not special:
            special = consume(extra)
            # Retain the joint requirement when one code cannot represent it.
            start = text.index(dollies)
            combined = text[start:extra.end()]
            if combined and not re.search(r"[.!?;\n]", combined) and not REDACTION_MARKER.search(combined):
                special = combined
            residual = "".join(remaining)
    # Ignore glue only after all meaningful parts have been accounted for.
    unexplained = bool(re.search(r"\w", re.sub(r"\b(?:и|но|а|все|эвакуатор)\b", "", residual, flags=re.I)))
    unresolved = bool(_LOADING_CONTEXT.search(residual))
    if dollies:
        tail = residual[text.index(dollies) + len(dollies):]
        if re.match(r"^[\s,]*(?:и|плюс|а также)\s+\w", tail, re.I):
            unresolved = True
    return LoadingFacts(flags, quotes, conflicts, obstacle, special, dollies, no_equipment, unexplained, unresolved)


def _clear_provider_statement(name: str, clause: str) -> bool:
    # A provider may describe free movement outside the Mock templates.
    # Require a positive cue in the complete assertion and exclude exceptions.
    if re.search(r"\b(?:только|при|но|не|кроме|после|до|лишь|для|частично|когда)\b|[?]", clause, re.I):
        return False
    if name == "wheels_locked":
        return bool(re.search(r"\bвсе\b.*\bкол[её]са\b.*\b(?:без сопротивления|беспрепятственно)\b", clause, re.I))
    return bool(re.search(r"\b(?:беспрепятственн\w*|без препятствий|без помех)\b", clause, re.I))


def apply_text_facts(text: str, fields: dict, evidence: dict[str, str]) -> None:
    """Reconcile a provider's working copy with explicit facts in the minimized text."""
    city = city_fact(text, fields.pop("city", None), evidence.pop("city", ""))
    if city:
        fields["city"], evidence["city"] = city

    loading = loading_facts(text)
    conditions = fields.pop("execution_conditions", None) or {}
    for name, topic in _TOPICS.items():
        path = f"execution_conditions.{name}"
        quote = evidence.get(path, "")
        value = conditions.get(name)
        prefix, _, suffix = text.partition(quote) if quote else ("", "", "")
        before = re.split(r"[.!?;\n]", prefix)[-1]
        after = re.split(r"[.!;\n]", suffix, maxsplit=1)[0]
        clause = before + quote + after
        normalized = quote.casefold().replace("ё", "е")
        grounded = (
            topic.search(normalized) and not _UNCERTAIN.search(clause) and "?" not in clause
            and not re.fullmatch(r"(?:нужен )?эвакуатор[.!]?|колеса[.!]?", normalized)
        )
        if name in loading.conflicts:
            conditions.pop(name, None)
            evidence.pop(path, None)
        elif name in loading.flags:
            local = loading.flags[name]
            if value is local and loading.quotes[name] in quote:
                continue
            if value is True and not local and grounded and loading.quotes[name] not in quote:
                # A separate adverse observation must survive to the conflict check.
                continue
            conditions[name] = local
            evidence[path] = loading.quotes[name]
        elif not grounded or (value is False and not _clear_provider_statement(name, clause)):
            conditions.pop(name, None)
            evidence.pop(path, None)

    details_path = "execution_conditions.details"
    note = evidence.get(details_path) or loading.special or loading.obstacle
    if note:
        conditions["details"] = evidence[details_path] = note
    if conditions:
        fields["execution_conditions"] = conditions

    path = "equipment_requirements"
    quote = evidence.get(path, "")
    # Keep a quoted list intact. Unknown codes require review downstream.
    codes = fields.get(path)
    if codes and _EQUIPMENT.search(quote.casefold().replace("ё", "е")) and (
        "wheel_dollies" not in codes or "тележ" in quote.casefold()
    ) and not _UNCERTAIN.search(quote) and not re.search(r"\bне (?:нуж\w*|требу\w*)", quote, re.I):
        return
    if loading.dollies and not loading.no_equipment:
        fields[path], evidence[path] = ["wheel_dollies"], loading.dollies
    elif loading.no_equipment and not loading.dollies:
        fields[path], evidence[path] = [], loading.no_equipment
    else:
        fields.pop(path, None)
        evidence.pop(path, None)
