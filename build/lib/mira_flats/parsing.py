"""Helpers to pull numbers and features out of Spanish/Catalan/English listing text."""

from __future__ import annotations

import re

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
