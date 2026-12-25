import asyncio
import base64
import json

import http_ece
import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils
from fastapi.testclient import TestClient

from mira_flats.app import Container, create_app
from mira_flats.config import Settings
from mira_flats.push import Vapid, b64url, b64url_decode, build_message

from .test_service_and_api import FakeSource, L

FCM = "https://fcm.googleapis.com/fcm/send/abc123"


class Browser:
    """A fake browser subscription that can decrypt what the server pushes to it."""

    def __init__(self, endpoint=FCM):
        self.endpoint = endpoint
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.auth = b"0123456789abcdef"
        pub = self.key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        self.json = {"endpoint": endpoint, "keys": {"p256dh": b64url(pub), "auth": b64url(self.auth)}}

    def decrypt(self, body: bytes) -> dict:
        return json.loads(http_ece.decrypt(body, private_key=self.key, auth_secret=self.auth, version="aes128gcm"))


class PushServiceMock:
    def __init__(self, status=201):
        self.status = status
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status)

    def client(self):
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))


@pytest.fixture
def setup(tmp_path):
    source = FakeSource("agency", [L("agency", "1", price=1200, size_m2=60, bedrooms=2, lat=41.40, lon=2.15,
                                       neighborhood="Vila de Gràcia")])
    mock = PushServiceMock()
    settings = Settings(db_path=str(tmp_path / "t.db"), agencies_file=None, public_mode=True, refresh_hours=0)
    c = Container(settings, sources=[source], push_client=mock.client())
    return c, source, mock


def test_vapid_header_is_a_valid_es256_jwt():
    vapid = Vapid.generate()
    header = vapid.authorization(FCM, "mailto:me@example.com")
    t, k = header.removeprefix("vapid t=").split(", k=")
    assert k == vapid.public_key
    head, claims, sig = t.split(".")
    payload = json.loads(b64url_decode(claims))
    assert payload["aud"] == "https://fcm.googleapis.com" and payload["sub"] == "mailto:me@example.com"
    raw = b64url_decode(sig)
    der = utils.encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), b64url_decode(k))
    pub.verify(der, f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))  # raises if invalid
    # the stored private key round-trips
    assert Vapid.from_string(vapid.private_string()).public_key == vapid.public_key


def test_subscribe_validation_and_key_persistence(setup, tmp_path):
    c, _, _ = setup
    with TestClient(create_app(c)) as client:
        key = client.get("/push/key").json()["public_key"]
        assert len(b64url_decode(key)) == 65
        b = Browser()
        assert client.post("/push/subscribe", json={**b.json, "lang": "es"}).status_code == 201
        assert client.post("/push/subscribe", json={**b.json, "lang": "es"}).status_code == 201  # idempotent
        assert len(c.db.list_push_subscriptions()) == 1
        evil = Browser("https://169.254.169.254/latest")
        assert client.post("/push/subscribe", json=evil.json).status_code == 400
        bad_keys = {**b.json, "keys": {"p256dh": "AAAA", "auth": "AAAA"}}
        assert client.post("/push/subscribe", json=bad_keys).status_code == 400

        # a renewed subscription inherits the language and replaces the old one
        renewed = Browser("https://fcm.googleapis.com/fcm/send/new")
        assert client.post("/push/subscribe", json={**renewed.json, "replaces": b.endpoint}).status_code == 201
        subs = c.db.list_push_subscriptions()
        assert [(s["endpoint"], s["lang"]) for s in subs] == [(renewed.endpoint, "es")]

        assert client.post("/push/unsubscribe", json={"endpoint": renewed.endpoint}).json() == {"removed": True}
        assert c.db.list_push_subscriptions() == []
        for path in ("/manifest.webmanifest", "/sw.js", "/icons/icon-192.png", "/icons/apple-touch-icon.png"):
            assert client.get(path).status_code == 200, path
        assert client.get("/icons/..%2Fsw.js").status_code == 404
    # the VAPID key survives a restart, so existing subscriptions keep working
    again = Container(Settings(db_path=str(tmp_path / "t.db"), agencies_file=None), sources=[])
    assert again.push.public_key == key


def test_new_listings_are_pushed_once_and_not_on_first_fill(setup):
    c, source, mock = setup
    b_en, b_es = Browser(), Browser("https://web.push.apple.com/QGx2")
    c.db.save_push_subscription(b_en.endpoint, b_en.json["keys"]["p256dh"], b_en.json["keys"]["auth"], "en", 10)
    c.db.save_push_subscription(b_es.endpoint, b_es.json["keys"]["p256dh"], b_es.json["keys"]["auth"], "es", 10)

    asyncio.run(c.service.refresh(_q()))  # empty site gets filled: no notification
    assert mock.requests == []

    asyncio.run(c.service.refresh(_q()))  # nothing new
    assert mock.requests == []

    # a brand-new flat, plus the known flat now also listed by a second agency (not new to visitors)
    source.listings.append(L("agency", "2", price=950, size_m2=40, bedrooms=1, lat=41.38, lon=2.17, neighborhood="El Raval"))
    c.service.sources.append(FakeSource("other", [L("other", "x", price=1190, size_m2=60, bedrooms=2, lat=41.40,
                                                     lon=2.15, neighborhood="Vila de Gràcia")]))
    asyncio.run(c.service.refresh(_q()))
    assert len(mock.requests) == 2
    by_host = {r.url.host: r for r in mock.requests}
    req = by_host["fcm.googleapis.com"]
    assert req.headers["content-encoding"] == "aes128gcm" and req.headers["authorization"].startswith("vapid t=")
    msg = b_en.decrypt(req.content)
    assert msg["title"] == "New flat for rent"
    assert msg["body"] == "950 €/mo · 1 bd · 40 m² · El Raval"
    assert msg["url"].startswith("/?listing=")
    assert b_es.decrypt(by_host["web.push.apple.com"].content)["title"] == "Nuevo piso en alquiler"


def test_gone_subscriptions_are_dropped(setup):
    c, source, mock = setup
    mock.status = 410
    b = Browser()
    c.db.save_push_subscription(b.endpoint, b.json["keys"]["p256dh"], b.json["keys"]["auth"], "en", 10)
    asyncio.run(c.service.refresh(_q()))
    source.listings.append(L("agency", "2", price=950, size_m2=40, bedrooms=1, lat=41.38, lon=2.17))
    asyncio.run(c.service.refresh(_q()))
    assert len(mock.requests) == 1
    assert c.db.list_push_subscriptions() == []


def test_summary_message_for_many():
    from mira_flats.models import StoredListing
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    ls = [
        StoredListing(source="a", source_id=str(i), url="https://a.test", operation="sale", price=p, district=d,
                      id=i, fingerprint=str(i), first_seen=now, last_seen=now)
        for i, (p, d) in enumerate([(320000, "Gràcia"), (250000, "Eixample"), (410000, "Gràcia"),
                                    (199000, "Sants-Montjuïc"), (500000, "Les Corts")])
    ]
    m = build_message("sale", ls, "en")
    assert m["title"] == "5 new flats for sale"
    assert m["body"] == "From 199.000 € · Gràcia, Eixample, Sants-Montjuïc…"
    assert m["url"] == "/?new=1&operation=sale"
    assert build_message("sale", ls, "es")["title"] == "5 pisos nuevos en venta"


def _q():
    from mira_flats.models import SearchQuery

    return SearchQuery(operation="rent")


def _subscribe(c, browser, lang="en", filters=None):
    c.db.save_push_subscription(browser.endpoint, browser.json["keys"]["p256dh"], browser.json["keys"]["auth"],
                                lang, 10, filters)


def test_filters_choose_what_each_device_hears_about(tmp_path):
    from mira_flats.models import PushFilters, SearchQuery

    rent = FakeSource("agency", [L("agency", "r0", price=1000, size_m2=50, bedrooms=1, lat=41.39, lon=2.16,
                                   neighborhood="Vila de Gràcia")])
    sale = FakeSource("sales", [L("sales", "s0", operation="sale", price=300000, size_m2=80, bedrooms=2,
                                  lat=41.38, lon=2.16, neighborhood="Sant Antoni")])
    mock = PushServiceMock()
    c = Container(Settings(db_path=str(tmp_path / "t.db"), agencies_file=None), sources=[rent, sale],
                  push_client=mock.client())
    everything, rent_only, cheap_gracia = Browser(), Browser("https://fcm.googleapis.com/fcm/send/r"), \
        Browser("https://fcm.googleapis.com/fcm/send/g")
    _subscribe(c, everything)
    _subscribe(c, rent_only, filters=PushFilters(operations=["rent"]))
    _subscribe(c, cheap_gracia, filters=PushFilters(operations=["rent"], max_price_rent=1500, min_bedrooms=2,
                                                    areas=["Gràcia"]))
    for op in ("rent", "sale"):
        asyncio.run(c.service.refresh(SearchQuery(operation=op)))  # first fill: silent
    assert mock.requests == []

    rent.listings += [
        L("agency", "r1", price=1400, size_m2=70, bedrooms=2, lat=41.402, lon=2.157, neighborhood="Vila de Gràcia"),
        L("agency", "r2", price=1300, size_m2=60, bedrooms=2, lat=41.375, lon=2.17, neighborhood="El Raval"),
    ]
    sale.listings.append(L("sales", "s1", operation="sale", price=250000, size_m2=60, bedrooms=2, lat=41.37,
                           lon=2.15, neighborhood="Sants"))
    for op in ("rent", "sale"):
        asyncio.run(c.service.refresh(SearchQuery(operation=op)))

    got: dict[str, list[dict]] = {}
    for req in mock.requests:
        b = {x.endpoint: x for x in (everything, rent_only, cheap_gracia)}[str(req.url)]
        got.setdefault(b.endpoint, []).append(b.decrypt(req.content))
    assert sorted(m["title"] for m in got[everything.endpoint]) == ["2 new flats for rent", "New flat for sale"]
    assert [m["title"] for m in got[rent_only.endpoint]] == ["2 new flats for rent"]
    (only,) = got[cheap_gracia.endpoint]
    assert only["title"] == "New flat for rent" and "Gràcia" in only["body"]


def test_summary_link_carries_the_filters():
    from datetime import datetime, timezone

    from mira_flats.models import PushFilters, StoredListing

    now = datetime.now(timezone.utc)
    ls = [StoredListing(source="a", source_id=str(i), url="https://a.test", price=1000 + i, id=i, fingerprint=str(i),
                        first_seen=now, last_seen=now) for i in range(2)]
    q = PushFilters(operations=["rent"], max_price_rent=1600, min_bedrooms=2, areas=["Gràcia"]).query("rent")
    assert build_message("rent", ls, "en", q)["url"] == "/?new=1&max_price=1600&min_bedrooms=2&area=Gr%C3%A0cia"


def test_subscribe_api_keeps_filters_and_old_databases_migrate(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    old = sqlite3.connect(path)  # the table as the first release created it
    old.execute("CREATE TABLE push_subscriptions (endpoint TEXT PRIMARY KEY, p256dh TEXT NOT NULL, auth TEXT NOT NULL,"
                " lang TEXT NOT NULL DEFAULT 'en', created_at TEXT NOT NULL)")
    b = Browser()
    old.execute("INSERT INTO push_subscriptions VALUES (?, ?, ?, 'es', '2026-12-14')",
                (b.endpoint, b.json["keys"]["p256dh"], b.json["keys"]["auth"]))
    old.commit(); old.close()

    c = Container(Settings(db_path=str(path), agencies_file=None), sources=[])
    (sub,) = c.db.list_push_subscriptions()
    assert sub["lang"] == "es" and sub["filters"].operations == ["rent", "sale"]  # old devices still get everything
    with TestClient(create_app(c)) as client:
        body = {**b.json, "filters": {"operations": ["rent"], "max_price_rent": 1200}}
        assert client.post("/push/subscribe", json=body).status_code == 201
        assert client.post("/push/subscribe", json={**b.json, "lang": "en"}).status_code == 201  # no filters: kept
        f = c.db.get_push_subscription(b.endpoint)["filters"]
        assert f.operations == ["rent"] and f.max_price_rent == 1200
        assert client.post("/push/subscribe", json={**b.json, "filters": {"operations": []}}).status_code == 422
