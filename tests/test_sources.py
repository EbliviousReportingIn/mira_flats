import asyncio
import json

import httpx

from mira_flats.http import PoliteClient
from mira_flats.models import SearchQuery
from mira_flats.sources.agency import AgencyConfig, AgencySource, CardSelectors, extract_jsonld
from mira_flats.sources.idealista import IdealistaSource

JSONLD_PAGE = """
<html><head>
<script type="application/ld+json">
{"@context": "https://schema.org", "@type": "ItemList", "itemListElement": [
  {"@type": "ListItem", "position": 1, "item": {
     "@type": "RealEstateListing", "name": "Bright 2-bed in Gràcia", "url": "/en/property/123",
     "offers": {"@type": "Offer", "price": "1450", "priceCurrency": "EUR"},
     "mainEntity": {"@type": "Apartment", "floorSize": {"@type": "QuantitativeValue", "value": 68, "unitCode": "MTK"},
        "numberOfRooms": 2, "numberOfBathroomsTotal": 1,
        "address": {"@type": "PostalAddress", "streetAddress": "Carrer de Verdi 50", "addressLocality": "Barcelona"},
        "geo": {"@type": "GeoCoordinates", "latitude": 41.4045, "longitude": 2.1571},
        "amenityFeature": [{"@type": "LocationFeatureSpecification", "name": "Lift", "value": true}]}}},
  {"@type": "ListItem", "position": 2, "item": {"@type": "Offer", "url": "https://agency.test/en/property/456",
     "price": 990, "itemOffered": {"@type": "Apartment", "name": "Studio in Raval", "numberOfRooms": 0}}}
]}
</script>
<script type="application/ld+json">{ broken json </script>
</head><body></body></html>
"""

CARDS_PAGE = """
<html><body>
<article class="card"><a class="link" href="/p/1">Piso en Sant Antoni</a>
  <span class="price">1.300 €/mes</span><span class="loc">Sant Antoni, Barcelona</span>
  <div class="feat">75 m² · 3 hab. · Ascensor · Amueblado</div></article>
<article class="card"><span>no link here</span></article>
</body></html>
"""


def test_extract_jsonld():
    items = extract_jsonld(JSONLD_PAGE, "https://agency.test/en/rent")
    assert len(items) == 2
    a, b = items
    assert a["url"] == "https://agency.test/en/property/123"
    assert a["price"] == 1450 and a["size_m2"] == 68 and a["bedrooms"] == 2 and a["bathrooms"] == 1
    assert a["elevator"] is True and a["lat"] == 41.4045
    assert a["address"] == "Carrer de Verdi 50, Barcelona"
    assert b["title"] == "Studio in Raval" and b["bedrooms"] == 0 and b["price"] == 990


def _site_transport(pages: dict[str, tuple[int, str]], hits: list[str]):
    def handler(request: httpx.Request) -> httpx.Response:
        hits.append(str(request.url))
        status, body = pages.get(str(request.url), (404, ""))
        return httpx.Response(status, text=body)

    return httpx.MockTransport(handler)


def test_agency_source_cards_and_robots():
    hits: list[str] = []
    pages = {
        "https://agency.test/robots.txt": (200, "User-agent: *\nDisallow: /private\n"),
        "https://agency.test/rent?page=1&max=1500": (200, CARDS_PAGE),
        "https://agency.test/rent?page=2&max=1500": (200, "<html></html>"),
    }
    client = PoliteClient("test-agent", min_interval=0, transport=_site_transport(pages, hits))
    source = AgencySource(
        AgencyConfig(
            name="agency",
            search_urls=["https://agency.test/rent?page={page}&max={max_price}", "https://agency.test/private/x"],
            max_pages=3,
            contact_email="hola@agency.test",
            selectors=CardSelectors(card="article.card", link="a.link", price=".price", address=".loc", features=".feat"),
        ),
        client,
    )
    listings = asyncio.run(source.fetch(SearchQuery(max_price=1500)))
    asyncio.run(client.aclose())

    assert len(listings) == 1
    l = listings[0]
    assert (l.price, l.size_m2, l.bedrooms, l.elevator, l.furnished) == (1300, 75, 3, True, True)
    assert l.url == "https://agency.test/p/1" and l.contact_email == "hola@agency.test"
    assert "https://agency.test/private/x" not in hits  # disallowed by robots.txt
    assert "https://agency.test/rent?page=3&max=1500" not in hits  # stopped at empty page 2


def test_polite_client_backs_off_on_429(monkeypatch):
    calls = {"n": 0}
    sleeps: list[float] = []

    def handler(request):
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "7"})
        return httpx.Response(200, text="ok")

    async def fake_sleep(s):
        sleeps.append(s)

    monkeypatch.setattr("mira_flats.http.asyncio.sleep", fake_sleep)
    client = PoliteClient("t", min_interval=0, transport=httpx.MockTransport(handler))
    assert asyncio.run(client.get_text("https://x.test/a")) == "ok"
    assert 7 in sleeps


def test_idealista_source():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/token":
            assert request.headers["authorization"].startswith("Basic ")
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        seen["auth"] = request.headers["authorization"]
        seen["form"] = dict(httpx.QueryParams(request.content.decode()))
        return httpx.Response(
            200,
            json={
                "totalPages": 1,
                "elementList": [
                    {
                        "propertyCode": "101", "price": 1400.0, "size": 70.0, "rooms": 2, "bathrooms": 1,
                        "address": "Carrer de Verdi", "neighborhood": "Vila de Gràcia", "district": "Gràcia",
                        "municipality": "Barcelona", "latitude": 41.4046, "longitude": 2.1572,
                        "url": "https://www.idealista.com/inmueble/101/", "operation": "rent", "hasLift": True,
                        "suggestedTexts": {"title": "Piso en Carrer de Verdi"},
                        "thumbnail": "https://img/1.jpg",
                        "contactInfo": {"commercialName": "Finques X", "phone1": {"phoneNumber": "930000000"}},
                    },
                    {"propertyCode": "102", "price": 900.0, "municipality": "L'Hospitalet de Llobregat",
                     "url": "https://www.idealista.com/inmueble/102/"},
                ],
            },
        )

    source = IdealistaSource("key", "secret", transport=httpx.MockTransport(handler))
    listings = asyncio.run(source.fetch(SearchQuery(max_price=1500, min_bedrooms=2, elevator=True)))
    assert seen["auth"] == "Bearer tok"
    assert seen["form"]["maxPrice"] == "1500"
    assert seen["form"]["bedrooms"] == "2,3,4"
    assert seen["form"]["elevator"] == "true"
    assert [l.source_id for l in listings] == ["101"]  # Hospitalet filtered out
    l = listings[0]
    assert l.agency_name == "Finques X" and l.contact_phone == "930000000" and l.elevator is True
