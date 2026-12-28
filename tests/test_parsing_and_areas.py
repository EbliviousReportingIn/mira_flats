import pytest

from mira_flats.areas import area_matches, canonical_area, district_of
from mira_flats.parsing import (
    parse_bedrooms,
    parse_elevator,
    parse_furnished,
    parse_lease_term,
    parse_number,
    parse_size,
)


@pytest.mark.parametrize(
    "text,expected",
    [
        ("1.250 €/mes", 1250),
        ("1,250 €", 1250),
        ("1.250,50 €", 1250.5),
        ("1,250.50", 1250.5),
        ("75,5 m²", 75.5),
        ("€ 2 100", 2100),
        ("1.234.567", 1234567),
        ("950€", 950),
        ("no price", None),
        (None, None),
    ],
)
def test_parse_number(text, expected):
    assert parse_number(text) == expected


def test_size_bedrooms_flags():
    assert parse_size("Piso de 85 m² con 3 hab.") == 85
    assert parse_size("70m2 útiles") == 70
    assert parse_bedrooms("Piso de 85 m² con 3 hab.") == 3
    assert parse_bedrooms("2 dormitoris, 1 bany") == 2
    assert parse_bedrooms("Bright studio near the beach") == 0
    assert parse_furnished("Se alquila sin amueblar") is False
    assert parse_furnished("Piso amueblado y con ascensor") is True
    assert parse_elevator("Piso amueblado y con ascensor") is True
    assert parse_elevator("4ª planta sin ascensor") is False
    assert parse_elevator("bonito piso") is None


def test_areas():
    assert canonical_area("gracia") == ("district", "Gràcia")
    assert canonical_area("Poblenou") == ("barri", "El Poblenou")
    assert canonical_area("Sant Antoni") == ("barri", "Sant Antoni")
    assert district_of("Vila de Gràcia") == "Gràcia"
    assert district_of("El Born") == "Ciutat Vella"

    # district term matches a listing that only knows its barri
    assert area_matches("Eixample", neighborhood="Sant Antoni", district=None, address=None)
    # barri term matches by canonical name and by free text in the address
    assert area_matches("poblenou", neighborhood="El Poblenou", district="Sant Martí", address=None)
    assert area_matches("Poblenou", neighborhood=None, district=None, address="Carrer de Pujades, Poblenou")
    assert not area_matches("Gràcia", neighborhood="El Raval", district="Ciutat Vella", address="Carrer de Gràcia?")
    # unknown terms fall back to substring
    assert area_matches("Diagonal", neighborhood=None, district=None, address="Avinguda Diagonal 400")


def test_find_area_in_location_text():
    from mira_flats.areas import find_area

    assert find_area("Pisos en venta en La Dreta") == ("barri", "La Dreta de l'Eixample")
    assert find_area("Sarrià, Barcelona ciudad") == ("barri", "Sarrià")
    assert find_area("Gran Via de Carles III, La Maternitat i Sant Ramon, Barcelona") == ("barri", "La Maternitat i Sant Ramon")
    assert find_area("Clot . Carrer de Besalú") == ("barri", "El Clot")
    assert district_of("El Borne ·") == "Ciutat Vella"
    assert find_area("Gavà Mar, Gavà") is None
    assert find_area("Barcelona") is None


@pytest.mark.parametrize(
    "value,expected",
    [
        ("2026-11-30T10:00:00Z", "2026-11-30T10:00"),
        ("2026-11-30", "2026-11-30T00:00"),
        ("Publicado hace 3 días", "2026-12-06T12:00"),
        ("fa 2 setmanes", "2026-11-25T12:00"),
        ("3 days ago", "2026-12-06T12:00"),
        ("Actualizado ayer", "2026-12-08T00:00"),
        ("Anunci publicat avui", "2026-12-09T00:00"),
        ("12/11/2026", "2026-11-12T00:00"),
        ("Publicado el 3 de noviembre", "2026-11-03T00:00"),
        ("28 dic", "2025-12-28T00:00"),  # no year and in the future: last year's
        (1764000000, "2025-11-24T16:00"),
        (1764000000000, "2025-11-24T16:00"),  # milliseconds
        ("2027-03-01", None),  # in the future
        ("1.200 €/mes", None),
        (None, None),
    ],
)
def test_parse_date(value, expected):
    from datetime import datetime, timezone

    from mira_flats.parsing import parse_date

    got = parse_date(value, now=datetime(2026, 12, 9, 12, tzinfo=timezone.utc))
    assert (got.strftime("%Y-%m-%dT%H:%M") if got else None) == expected


@pytest.mark.parametrize("text, expected", [
    ("Piso de alquiler temporal en el Clot", "short"),
    ("La finalidad del contrato es temporal.", "short"),
    ("Condiciones: Alquiler de temporada, superior a 32 días", "short"),
    ("destinado a un alquiler de media estancia", "short"),
    ("MONTHLY RENTAL ShBarcelona presents this penthouse", "short"),
    ("Contrato de 11 meses", "short"),
    ("Contrato de 12 meses", "long"),
    ("Alquiler de larga estancia con dos años de obligado cumplimiento", "long"),
    ("The contract duration is 5 years.", "long"),
    ("No se acepta alquiler temporal", "long"),
    ("Una vivienda elegante y atemporal", None),
    ("confort durante todo el año, independientemente de la temporada", None),
    ("No consta contrato de arrendamiento de vivienda en los últimos 5 años", None),
    ("Monthly rental: 1200 €", None),
    ("Alquiler temporal o larga estancia", None),  # says both
    (None, None),
])
def test_parse_lease_term(text, expected):
    assert parse_lease_term(text) == expected
