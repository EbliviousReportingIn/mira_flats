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
