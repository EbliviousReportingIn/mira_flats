"""Helpers to pull numbers and features out of Spanish/Catalan/English listing text."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone

_NUMBER = re.compile(r"\d{1,3}(?:[.,\s  ]\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d+)?")


def parse_number(text: str | None) -> float | None:
    """'1.250 €/mes' -> 1250, '1,250.50' -> 1250.5, '75,5 m²' -> 75.5."""
    if text is None:
        return None
    if isinstance(text, (int, float)):
        return float(text)
    m = _NUMBER.search(str(text))
    if not m:
        return None
    s = re.sub(r"[\s  ]", "", m.group(0))
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s or "." in s:
        sep = "," if "," in s else "."
        parts = s.split(sep)
        if len(parts) > 2 or len(parts[-1]) == 3:  # thousands separator(s)
            s = s.replace(sep, "")
        else:
            s = s.replace(sep, ".")
    try:
        return float(s)
    except ValueError:
        return None


_SIZE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:m²|m2|m\b|mts|metros|metres|sq\.?\s*m)", re.I)
_BEDROOMS = re.compile(
    r"(\d+)\s*(?:hab\b|habs\b|hab\.|habitaci|dormitori|bedroom|beds?\b|rooms?\b|dorm)", re.I
)
_BEDROOMS_LABELLED = re.compile(r"(?:bedrooms?|dormitorios?|habitaciones|habs?)\s*:\s*(\d+)", re.I)
_STUDIO = re.compile(r"\b(?:estudio|estudi|studio)\b", re.I)
_BATHROOMS = re.compile(r"(\d+)\s*(?:baños?|banys?|bathrooms?|wc|aseos?)", re.I)


def parse_size(text: str | None) -> float | None:
    if not text:
        return None
    m = _SIZE.search(text)
    return parse_number(m.group(1)) if m else None


def parse_bedrooms(text: str | None) -> int | None:
    if not text:
        return None
    m = _BEDROOMS.search(text) or _BEDROOMS_LABELLED.search(text)
    if m:
        return int(m.group(1))
    return 0 if _STUDIO.search(text) else None


def parse_bathrooms(text: str | None) -> int | None:
    if not text:
        return None
    m = _BATHROOMS.search(text)
    return int(m.group(1)) if m else None


def _flag(text: str | None, negative: str, positive: str) -> bool | None:
    if not text:
        return None
    if re.search(negative, text, re.I):
        return False
    if re.search(positive, text, re.I):
        return True
    return None


def parse_furnished(text: str | None) -> bool | None:
    return _flag(
        text,
        r"\b(?:sin amueblar|no amueblado|sense moblar|sense mobles|unfurnished|not furnished)\b",
        r"\b(?:amueblad[oa]|moblat|amb mobles|furnished)\b",
    )


def parse_elevator(text: str | None) -> bool | None:
    return _flag(
        text,
        r"\b(?:sin ascensor|sense ascensor|no lift|no elevator|without (?:a )?lift)\b",
        r"\b(?:ascensor|lift|elevator)\b",
    )


_RENTAL = r"(?:alquiler(?:es)?|lloguers?|arrendamiento|contrat[oe]?|contracte|pisos?|pis|[áa]tico|[àa]tic|apartamento|apartament|vivienda|habitatge|estancia|estada)"
_NOT_SHORT_TERM = re.compile(
    rf"\b(?:no|not|sin|sense)\b[^.;|]{{0,25}}(?:\btemporal\b|\b(?:de|por|per) temporadas?\b|\bshort[- ]?(?:term|let)|\bseasonal\b)", re.I
)
_SHORT_TERM = re.compile(
    rf"\b{_RENTAL}\b[^.;|]{{0,30}}\b(?:temporal|(?:de|por|per) temporadas?)\b"
    r"|\b(?:alquiler|lloguer) por meses\b|\blloguer per mesos\b"
    r"|\b(?:corta|media|curta|mitjana) (?:estancia|estada|temporada)\b"
    r"|\b(?:short|mid|medium)[- ]?term\b|\b(?:seasonal|temporary) (?:rent|let|lease|contract)"
    r"|\bmonthly rentals?\b(?!\s*(?:price|amount|cost|is\b|of\b|[:€\d]))",
    re.I,
)
_LONG_TERM = re.compile(
    r"\b(?:larga|llarga) (?:estancia|estada|duraci[óo]n?|temp)|\blong[- ]?term\b|\b(?:vivienda|habitatge) habitual\b", re.I
)
_CONTRACT_LENGTH = re.compile(
    r"\b(?:contract|contrat[oe]?|contracte|lease)\s+(?:duration\s+|length\s+)?(?:is|of|for|de|por|per|m[íi]nimo(?: de)?|minimum(?: of)?)"
    r"\s+(\d+)\s*(mes(?:es|os)?|months?|a[ñn]os?|anys?|years?)\b",
    re.I,
)


def parse_lease_term(text: str | None) -> str | None:
    """'short' (1-11 months), 'long' (12+), or None when the text doesn't say or says both."""
    if not text:
        return None
    found = set()
    if _NOT_SHORT_TERM.search(text):
        found.add("long")
        text = _NOT_SHORT_TERM.sub(" ", text)
    if _SHORT_TERM.search(text):
        found.add("short")
    if _LONG_TERM.search(text):
        found.add("long")
    for n, unit in _CONTRACT_LENGTH.findall(text):
        found.add("short" if unit.lower().startswith("m") and int(n) < 12 else "long")
    return found.pop() if len(found) == 1 else None


def enrich_from_text(fields: dict, text: str | None) -> dict:
    """Fill missing size/bedrooms/etc. in `fields` from a free-text blob."""
    if not text:
        return fields
    fields.setdefault("size_m2", None)
    if fields.get("size_m2") is None:
        fields["size_m2"] = parse_size(text)
    if fields.get("bedrooms") is None:
        fields["bedrooms"] = parse_bedrooms(text)
    if fields.get("bathrooms") is None:
        fields["bathrooms"] = parse_bathrooms(text)
    if fields.get("furnished") is None:
        fields["furnished"] = parse_furnished(text)
    if fields.get("elevator") is None:
        fields["elevator"] = parse_elevator(text)
    return fields


# --- publication dates ----------------------------------------------------------

_MONTHS = {
    # es / ca / en, first three letters are enough to tell them apart
    "ene": 1, "gen": 1, "jan": 1, "feb": 2, "mar": 3, "abr": 4, "apr": 4, "may": 5, "mai": 5, "mig": 5,
    "jun": 6, "jul": 7, "ago": 8, "ag": 8, "aug": 8, "sep": 9, "set": 9, "oct": 10, "nov": 11,
    "dic": 12, "des": 12, "dec": 12,
}
_UNITS = {
    "min": timedelta(minutes=1), "hor": timedelta(hours=1), "hour": timedelta(hours=1), "h": timedelta(hours=1),
    "d": timedelta(days=1), "dí": timedelta(days=1), "di": timedelta(days=1), "day": timedelta(days=1),
    "sem": timedelta(weeks=1), "set": timedelta(weeks=1), "week": timedelta(weeks=1),
    "mes": timedelta(days=30), "month": timedelta(days=30),
}
_NUM_DATE = re.compile(r"\b(\d{1,2})[/.-](\d{1,2})[/.-](\d{2,4})\b")
_ISO_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2}))?)?")
_WORD_DATE = re.compile(r"\b(\d{1,2})\s+(?:de\s+|d['’]\s*)?([a-zà-ü]{3,})\.?(?:\s+(?:de\s+)?(\d{4}))?", re.I)
_RELATIVE = re.compile(
    r"(?:hace|fa|ago)?\s*(\d+|un|una|uno|a|an|one)\s+(min|minutos?|minuts?|horas?|hores?|hours?|h|d[ií]as?|dies|days?|d|"
    r"semanas?|setmanes?|setmana|weeks?|mes(?:es|os)?|months?)\b(?:\s+ago)?",
    re.I,
)
_TODAY = re.compile(r"\b(?:hoy|avui|today)\b", re.I)
_YESTERDAY = re.compile(r"\b(?:ayer|ahir|yesterday)\b", re.I)


def _unit(word: str) -> timedelta | None:
    w = word.lower()
    for prefix, delta in sorted(_UNITS.items(), key=lambda kv: -len(kv[0])):
        if w.startswith(prefix):
            return delta
    return None


def parse_date(value, *, now: datetime | None = None) -> datetime | None:
    """Publication date from whatever a source gives: ISO strings, Unix timestamps,
    '12/11/2026', '3 de noviembre', 'Publicado hace 3 días', 'fa 2 setmanes', 'ayer'.

    Returns an aware UTC datetime, or None if nothing plausible is found. Dates
    in the future (beyond clock skew) are rejected rather than trusted."""
    now = now or datetime.now(timezone.utc)
    result: datetime | None = None
    if value is None or isinstance(value, bool) or value == "":
        return None
    if isinstance(value, datetime):
        result = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    elif isinstance(value, date):
        result = datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    elif isinstance(value, (int, float)):
        ts = float(value) / (1000 if value > 1e11 else 1)  # milliseconds vs seconds
        try:
            result = datetime.fromtimestamp(ts, timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    else:
        text = str(value).strip()
        if text.isdigit() and len(text) in (10, 13):
            return parse_date(int(text), now=now)
        try:
            result = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if result.tzinfo is None:
                result = result.replace(tzinfo=timezone.utc)
        except ValueError:
            result = _parse_text_date(text, now)
    if result is None or result > now + timedelta(days=1) or result.year < 2000:
        return None
    return result.astimezone(timezone.utc)


def _parse_text_date(text: str, now: datetime) -> datetime | None:
    if m := _ISO_DATE.search(text):
        y, mo, d, hh, mm, ss = (int(x) if x else 0 for x in m.groups())
        try:
            return datetime(y, mo, d, hh, mm, ss, tzinfo=timezone.utc)
        except ValueError:
            return None
    if m := _NUM_DATE.search(text):
        d, mo, y = (int(x) for x in m.groups())
        y += 2000 if y < 100 else 0
        try:
            return datetime(y, mo, d, tzinfo=timezone.utc)  # Spanish order: day/month/year
        except ValueError:
            return None
    if _TODAY.search(text):
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    if _YESTERDAY.search(text):
        return (now - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    if m := _RELATIVE.search(text):
        n = 1 if not m.group(1).isdigit() else int(m.group(1))
        unit = _unit(m.group(2))
        if unit is not None:
            return now - n * unit
    if m := _WORD_DATE.search(text):
        month = _MONTHS.get(m.group(2).lower()[:3]) or _MONTHS.get(m.group(2).lower()[:2])
        if month:
            year = int(m.group(3)) if m.group(3) else now.year
            try:
                result = datetime(year, month, int(m.group(1)), tzinfo=timezone.utc)
            except ValueError:
                return None
            if not m.group(3) and result > now + timedelta(days=1):
                result = result.replace(year=year - 1)  # "28 dic" seen in January
            return result
    return None
