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
     "datePosted": "2026-11-28T09:30:00+01:00",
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
    assert a["published_at"].isoformat() == "2026-11-28T08:30:00+00:00"
    assert "published_at" not in b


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


NEXT_PAGE = """<html><body>
<a href="/l/carrer-verdi--101">card</a><a href="/l/local--102">card</a>
<script id="__NEXT_DATA__" type="application/json">{"props": {"pageProps": {"initialProperties": {"data": [
  {"id": 101, "property_type_id": 9, "situation": "Verdi - Torrent", "price": 1300, "surface": 62,
   "zone": {"description": "Gràcia"}, "default_image": "img/101.jpg",
   "texts": [{"description": "<p>Bright <b>flat</b></p>"}],
   "features": [{"name": "bedrooms", "value": 2}, {"name": "elevator", "value": 0}]},
  {"id": 102, "property_type_id": 6, "situation": "Local", "price": 900, "surface": 80, "zone": {"description": "Gràcia"},
   "features": [{"name": "bedrooms", "value": 0}]}
]}}}}</script></body></html>"""

VUE_PAGE = """<html><body><template><estates-index>
<estate-card :estate='{"id": 7, "detail_url": "https://shop.test/venta/7.html", "title": "Piso en venta",
  "price": "350.000 €", "surface": "106 m<sup>2</sup>", "rooms": "4 dorm.", "subtitle": "Barcelona, Sant Andreu"}'></estate-card>
</estates-index></template></body></html>"""


def test_embedded_json_next_data():
    from mira_flats.sources.agency import EmbeddedJson, extract_embedded_json

    cfg = EmbeddedJson.model_validate({
        "selector": "script#__NEXT_DATA__",
        "items_path": "props.pageProps.initialProperties.data",
        "include": {"property_type_id": [9]},
        "link_pattern": "--{id}$",
        "fields": {
            "id": "id", "title": "situation", "price": "price", "size_m2": "surface",
            "bedrooms": "features[name=bedrooms].value",
            "elevator": {"path": "features[name=elevator].value", "true_only": True},
            "neighborhood": "zone.description", "description": "texts.0.description",
            "image": {"path": "default_image", "prefix": "https://cdn.test/"},
        },
    })
    [item] = extract_embedded_json(NEXT_PAGE, "https://agency.test/rent", cfg)  # commercial premises excluded
    assert item["url"] == "https://agency.test/l/carrer-verdi--101"
    assert (item["price"], item["size_m2"], item["bedrooms"]) == (1300, 62, 2)
    assert "elevator" not in item  # 0 with true_only means unknown
    assert item["description"] == "Bright flat"
    assert item["images"] == ["https://cdn.test/img/101.jpg"]


def test_agency_embedded_json_operation_and_404_pagination():
    hits: list[str] = []
    pages = {
        "https://shop.test/robots.txt": (404, ""),
        "https://shop.test/venta/pag-1": (200, VUE_PAGE),
        "https://shop.test/venta/pag-2": (404, "not found"),
        "https://shop.test/alquiler/pag-1": (200, "<html></html>"),
    }
    client = PoliteClient("t", min_interval=0, transport=_site_transport(pages, hits))
    source = AgencySource(
        AgencyConfig.model_validate({
            "name": "shop",
            "search_urls": [
                {"url": "https://shop.test/alquiler/pag-{page}", "operation": "rent"},
                {"url": "https://shop.test/venta/pag-{page}", "operation": "sale"},
            ],
            "max_pages": 5,
            "embedded_json": {
                "selector": "estate-card", "attribute": ":estate",
                "fields": {"id": "id", "url": "detail_url", "title": "title", "price": "price", "size_m2": "surface",
                           "bedrooms": "rooms", "neighborhood": {"path": "subtitle", "split": ","}},
            },
        }),
        client,
    )
    sales = asyncio.run(source.fetch(SearchQuery(operation="sale")))
    asyncio.run(client.aclose())
    assert [(l.price, l.size_m2, l.bedrooms, l.neighborhood, l.operation) for l in sales] == [
        (350000, 106, 4, "Sant Andreu", "sale")
    ]
    assert "https://shop.test/venta/pag-3" not in hits  # stopped at the 404 on page 2
    assert not any("alquiler" in h for h in hits)  # rent URL not fetched for a sale query


CARDS_V2 = """<html><body>
<div class="results">
  <div class="card"><a href="/p/1"><h3>Piso con terraza</h3></a>
    <div class="loc">Pisos en venta en La Dreta</div>
    <div class="feat">95 m²</div><div class="feat">Bedrooms: 3</div><div class="feat">2 Baños</div>
    <p>Ref 7 · 3 2.995.000€</p>
    <div class="img" style="background-image: url('/img/1.jpg')"></div></div>
  <div class="card"><a href="/p/2"><h3>Ático</h3></a><div class="loc">Gavà Mar, Gavà</div><p>450.000 €</p></div>
  <div class="card"><a href="/p/3"><h3>Agency info</h3></a><div class="loc">Barcelona</div></div>
</div></body></html>"""


def test_cards_v2_defaults_and_filters():
    from mira_flats.sources.agency import extract_cards

    sel = CardSelectors(card="div.card", neighborhood=".loc", features=".feat", image="div.img")
    first, second, third = extract_cards(CARDS_V2, "https://a.test/", sel)
    assert first["title"] == "Piso con terraza"  # first heading by default
    assert first["price"] == 2995000  # euro amount found in card text, not the stray "3"
    assert (first["size_m2"], first["bedrooms"]) == (95, 3)  # "Bedrooms: 3" label style
    assert first["images"] == ["https://a.test/img/1.jpg"]  # CSS background-image
    assert third["price"] is None

    pages = {"https://a.test/robots.txt": (404, ""), "https://a.test/list": (200, CARDS_V2)}
    client = PoliteClient("t", min_interval=0, transport=_site_transport(pages, []))
    source = AgencySource(
        AgencyConfig(name="a", search_urls=["https://a.test/list"], operation="sale", selectors=sel,
                     require_text={"neighborhood": "venta"}),
        client,
    )
    listings = asyncio.run(source.fetch(SearchQuery(operation="sale")))
    asyncio.run(client.aclose())
    # /p/2 fails require_text, /p/3 has no price/size/bedrooms
    assert [l.url for l in listings] == ["https://a.test/p/1"]


def test_per_url_require_text_and_rent_guard():
    page = """<div class="list">
      <a href="/propiedades/alquiler/a/1"><h2>A</h2><p>2.500 €</p></a>
      <a href="/propiedades/venta/b/2"><h2>B</h2><p>900.000 €</p></a>
      <a href="/propiedades/alquiler/c/3"><h2>C</h2><p>1.480.000 €</p></a></div>"""
    pages = {"https://m.test/robots.txt": (404, ""), "https://m.test/zone": (200, page)}
    client = PoliteClient("t", min_interval=0, transport=_site_transport(pages, []))
    cfg = AgencyConfig.model_validate({
        "name": "m",
        "search_urls": [
            {"url": "https://m.test/zone", "operation": "rent", "require_text": {"url": "/propiedades/alquiler/"}},
            {"url": "https://m.test/zone", "operation": "sale", "require_text": {"url": "/propiedades/venta/"}},
        ],
        "selectors": {"card": "div.list > a"},
    })
    src = AgencySource(cfg, client)
    rent = asyncio.run(src.fetch(SearchQuery(operation="rent")))
    sale = asyncio.run(src.fetch(SearchQuery(operation="sale")))
    asyncio.run(client.aclose())
    assert [l.price for l in rent] == [2500]  # the 1.48M "rental" is dropped
    assert [l.price for l in sale] == [900000]


def test_price_from_card_text():
    from mira_flats.sources.agency import _EURO_AMOUNT
    from mira_flats.parsing import parse_number

    def price(text):
        m = _EURO_AMOUNT.search(text)
        return parse_number(m.group(1) or m.group(2))

    assert price("Disponible 05-02-2027 | 742,19€ / mes") == 742.19
    assert price("Bedrooms: 3 2.995.000€") == 2995000
    assert price("€ 1.200 / month") == 1200


def test_publication_date_from_cards_embedded_json_and_detail():
    from mira_flats.sources.agency import EmbeddedJson, extract_cards, extract_detail, extract_embedded_json

    html = """<div class="c"><a href="/p/1">Piso</a> 1.000 € <time datetime="2026-11-20">20 nov</time></div>
    <div class="c"><a href="/p/2">Piso</a> 900 € <span class="d">Publicado el 02/12/2026</span></div>
    <div class="c"><a href="/p/3">Piso</a> 800 € 1 mes de fianza</div>"""
    a, b, c = extract_cards(html, "https://a.test/", CardSelectors(card="div.c", published="time, .d"))
    assert a["published_at"].date().isoformat() == "2026-11-20"
    assert b["published_at"].date().isoformat() == "2026-12-02"
    assert "published_at" not in c  # free card text is never read as a date

    page = """<script id="d" type="application/json">[{"u": "/x/1", "price": 1000, "created": 1764000000}]</script>"""
    cfg = EmbeddedJson(selector="#d", fields={"url": "u", "price": "price", "published_at": "created"})
    (item,) = extract_embedded_json(page, "https://a.test/", cfg)
    assert item["published_at"].date().isoformat() == "2025-11-24"

    detail = """<html><head><meta property="article:published_time" content="2026-12-01T08:00:00Z"></head></html>"""
    assert extract_detail(detail, "https://a.test/x/1")["published_at"].isoformat() == "2026-12-01T08:00:00+00:00"


def test_lease_term_from_listing_text_then_agency_default():
    page = """<article class="card"><a href="/p/1"><h3>Piso en Gràcia</h3></a> 1.300 € La finalidad del contrato es temporal.</article>
      <article class="card"><a href="/p/2"><h3>Piso en Sants</h3></a> 1.200 € 60 m²</article>"""
    pages = {"https://agency.test/rent": (200, page), "https://agency.test/sale": (200, page)}

    def fetch(operation, **cfg):
        client = PoliteClient("t", min_interval=0, transport=_site_transport(pages, []))
        config = AgencyConfig(name="a", selectors=CardSelectors(card="article.card"), search_urls=[
            {"url": "https://agency.test/rent", "operation": "rent"},
            {"url": "https://agency.test/sale", "operation": "sale"}], **cfg)
        return [l.lease_term for l in asyncio.run(AgencySource(config, client).fetch(SearchQuery(operation=operation)))]

    assert fetch("rent") == ["short", None]
    assert fetch("rent", lease_term="long") == ["short", "long"]
    assert fetch("sale", lease_term="long") == [None, None]
