"""Barcelona districts and barris, plus fuzzy matching of user-supplied area names."""

from __future__ import annotations

import re
import unicodedata

DISTRICTS: dict[str, list[str]] = {
    "Ciutat Vella": [
        "El Raval", "El Barri Gòtic", "La Barceloneta", "Sant Pere, Santa Caterina i la Ribera",
    ],
    "Eixample": [
        "El Fort Pienc", "La Sagrada Família", "La Dreta de l'Eixample",
        "L'Antiga Esquerra de l'Eixample", "La Nova Esquerra de l'Eixample", "Sant Antoni",
    ],
    "Sants-Montjuïc": [
        "El Poble-sec", "La Marina del Prat Vermell", "La Marina de Port", "La Font de la Guatlla",
        "Hostafrancs", "La Bordeta", "Sants-Badal", "Sants",
    ],
    "Les Corts": ["Les Corts", "La Maternitat i Sant Ramon", "Pedralbes"],
    "Sarrià-Sant Gervasi": [
        "Vallvidrera, el Tibidabo i les Planes", "Sarrià", "Les Tres Torres",
        "Sant Gervasi-la Bonanova", "Sant Gervasi-Galvany", "El Putxet i el Farró",
    ],
    "Gràcia": [
        "Vallcarca i els Penitents", "El Coll", "La Salut", "La Vila de Gràcia",
        "El Camp d'en Grassot i Gràcia Nova",
    ],
    "Horta-Guinardó": [
        "El Baix Guinardó", "Can Baró", "El Guinardó", "La Font d'en Fargues", "El Carmel",
        "La Teixonera", "Sant Genís dels Agudells", "Montbau", "La Vall d'Hebron", "La Clota", "Horta",
    ],
    "Nou Barris": [
        "Vilapicina i la Torre Llobeta", "Porta", "El Turó de la Peira", "Can Peguera",
        "La Guineueta", "Canyelles", "Les Roquetes", "Verdun", "La Prosperitat", "La Trinitat Nova",
        "Torre Baró", "Ciutat Meridiana", "Vallbona",
    ],
    "Sant Andreu": [
        "La Trinitat Vella", "Baró de Viver", "El Bon Pastor", "Sant Andreu", "La Sagrera",
        "El Congrés i els Indians", "Navas",
    ],
    "Sant Martí": [
        "El Camp de l'Arpa del Clot", "El Clot", "El Parc i la Llacuna del Poblenou",
        "La Vila Olímpica del Poblenou", "El Poblenou", "Diagonal Mar i el Front Marítim del Poblenou",
        "El Besòs i el Maresme", "Provençals del Poblenou", "Sant Martí de Provençals", "La Verneda i la Pau",
    ],
}

# Common names people (and portals) use that differ from the official ones.
ALIASES: dict[str, str] = {
    "gotic": "El Barri Gòtic",
    "gothic quarter": "El Barri Gòtic",
    "born": "Sant Pere, Santa Caterina i la Ribera",
    "el born": "Sant Pere, Santa Caterina i la Ribera",
    "la ribera": "Sant Pere, Santa Caterina i la Ribera",
    "poble sec": "El Poble-sec",
    "poblenou": "El Poblenou",
    "poble nou": "El Poblenou",
    "22@": "El Parc i la Llacuna del Poblenou",
    "vila olimpica": "La Vila Olímpica del Poblenou",
    "sagrada familia": "La Sagrada Família",
    "dreta eixample": "La Dreta de l'Eixample",
    "esquerra eixample": "Eixample",
    "galvany": "Sant Gervasi-Galvany",
    "bonanova": "Sant Gervasi-la Bonanova",
    "putxet": "El Putxet i el Farró",
    "gracia nova": "El Camp d'en Grassot i Gràcia Nova",
    "vila de gracia": "La Vila de Gràcia",
    "sarria sant gervasi": "Sarrià-Sant Gervasi",
    "sants montjuic": "Sants-Montjuïc",
    "horta guinardo": "Horta-Guinardó",
    "clot": "El Clot",
    "raval": "El Raval",
    "la dreta": "La Dreta de l'Eixample",
    "antiga esquerra": "L'Antiga Esquerra de l'Eixample",
    "nova esquerra": "La Nova Esquerra de l'Eixample",
    "esquerra de l eixample": "Eixample",
    "barceloneta": "La Barceloneta",
    "maternitat": "La Maternitat i Sant Ramon",
    "pedralbes": "Pedralbes",
    "tres torres": "Les Tres Torres",
    "turo park": "Sant Gervasi-Galvany",
    "diagonal mar": "Diagonal Mar i el Front Marítim del Poblenou",
    "vallcarca": "Vallcarca i els Penitents",
    "putget": "El Putxet i el Farró",
    "vallvidrera": "Vallvidrera, el Tibidabo i les Planes",
    "tibidabo": "Vallvidrera, el Tibidabo i les Planes",
    "borne": "Sant Pere, Santa Caterina i la Ribera",
    "el borne": "Sant Pere, Santa Caterina i la Ribera",
    "santa caterina": "Sant Pere, Santa Caterina i la Ribera",
    "sant pere i santa caterina": "Sant Pere, Santa Caterina i la Ribera",
    "sant gervasi": "Sarrià-Sant Gervasi",
    "st gervasi": "Sarrià-Sant Gervasi",
    "vilapicina": "Vilapicina i la Torre Llobeta",
    "la marina del port": "La Marina de Port",
}


def norm(text: str | None) -> str:
    """Lowercase, strip accents and punctuation: 'L'Antiga Esquerra' -> 'l antiga esquerra'."""
    if not text:
        return ""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = re.sub(r"[^a-z0-9@]+", " ", text.lower())
    return text.strip()


_DISTRICT_BY_NORM = {norm(d): d for d in DISTRICTS}
_BARRI_TO_DISTRICT = {norm(b): d for d, barris in DISTRICTS.items() for b in barris}
_BARRI_BY_NORM = {norm(b): b for barris in DISTRICTS.values() for b in barris}
_ARTICLES = re.compile(r"^(el|la|les|els|l)\s+")


def _strip_article(n: str) -> str:
    return _ARTICLES.sub("", n)


def canonical_area(name: str) -> tuple[str, str] | None:
    """Return ('district'|'barri', canonical name) for a user-supplied area, or None."""
    n = norm(name)
    if n in ALIASES:
        n = norm(ALIASES[n])
    if n in _DISTRICT_BY_NORM:
        return "district", _DISTRICT_BY_NORM[n]
    for candidate in (n, _strip_article(n)):
        for bn, barri in _BARRI_BY_NORM.items():
            if candidate == bn or candidate == _strip_article(bn):
                return "barri", barri
    return None


_ALL_NAMES = sorted(
    [(norm(a), t) for a, t in ALIASES.items()]
    + [(norm(d), d) for d in DISTRICTS]
    + [(norm(b), b) for bs in DISTRICTS.values() for b in bs]
    + [(_strip_article(norm(b)), b) for bs in DISTRICTS.values() for b in bs],
    key=lambda x: -len(x[0]),
)


def find_area(text: str | None) -> tuple[str, str] | None:
    """Find a district or barri inside listing location text, e.g. "Pisos en venta en La Dreta",
    "Sarrià, Barcelona ciudad" or "Gran Via de Carles III, La Maternitat i Sant Ramon, Barcelona".

    Comma-separated parts are tried from the end (the most specific place usually comes just
    before the city), exact names first, then names contained in a part.
    """
    if not text:
        return None
    parts = [p for p in reversed(text.split(",")) if norm(p) not in ("", "barcelona", "barcelona ciudad", "barcelona capital")]
    for part in parts:
        found = canonical_area(part)
        if found:
            return found
    for part in parts:
        padded = f" {norm(part)} "
        for name, target in _ALL_NAMES:
            if len(name) >= 4 and f" {name} " in padded:
                return canonical_area(target)
    return None


def district_of(name: str | None) -> str | None:
    """Map a district or barri name (any spelling, or location text containing one) to its district."""
    if not name:
        return None
    found = find_area(name)
    if found is None:
        return None
    kind, canonical = found
    return canonical if kind == "district" else _BARRI_TO_DISTRICT[norm(canonical)]


def area_matches(term: str, *, neighborhood: str | None, district: str | None, address: str | None) -> bool:
    """Does a listing located at (neighborhood, district, address) match the user's area term?"""
    found = canonical_area(term)
    if found:
        kind, canonical = found
        listing_district = district_of(district) or district_of(neighborhood)
        listing_barri = find_area(neighborhood)
        if kind == "district" and listing_district:
            return listing_district == canonical
        if kind == "barri" and listing_barri and listing_barri[0] == "barri":
            return listing_barri == found
        if kind == "barri" and listing_district and listing_district != _BARRI_TO_DISTRICT[norm(canonical)]:
            return False
        # Structured location unknown: fall back to text. (Avoids "Passeig de Gràcia"
        # — which is in Eixample — matching the Gràcia district when the district is known.)
        needle = _strip_article(norm(canonical))
    else:
        needle = norm(term)
    if not needle:
        return False
    haystack = " ".join(norm(x) for x in (neighborhood, district, address) if x)
    return needle in haystack
