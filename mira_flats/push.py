"""Browser (Web Push) notifications about new listings.

Visitors subscribe from the web UI (`/push/subscribe`). When a refresh finds flats that weren't
on the site before, every subscriber gets one notification per operation (rent / sale).

Web Push is implemented directly: VAPID (RFC 8292) signs a short JWT with the server's P-256
key, and the payload is encrypted for each browser with `aes128gcm` (RFC 8291) via http_ece.
The VAPID key pair is generated on first use and stored in the database, unless
MIRA_FLATS_VAPID_PRIVATE_KEY provides one. Keep it stable: subscriptions are tied to it.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import time
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit

import http_ece
import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils

from .matching import matches
from .models import PushFilters, SearchQuery, StoredListing

log = logging.getLogger(__name__)

# Only browsers' own push services are contacted, so a subscription can't make the server
# send requests to arbitrary hosts.
PUSH_HOST_SUFFIXES = (
    "fcm.googleapis.com",            # Chrome, Edge on Android, Samsung Internet, Opera, Brave
    "push.services.mozilla.com",     # Firefox
    "push.apple.com",                # Safari, iOS / iPadOS home-screen apps
    "notify.windows.com",            # Edge on Windows
)
MAX_SUBSCRIPTIONS = 20_000
SUMMARY_AREAS = 3
PARALLEL_SENDS = 20
DEFAULT_SUBJECT = "mailto:hello@gimaev.com"


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def b64url_decode(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class SubscriptionError(ValueError):
    pass


def validate_subscription(endpoint: str, p256dh: str, auth: str) -> None:
    parts = urlsplit(endpoint)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not any(host == s or host.endswith("." + s) for s in PUSH_HOST_SUFFIXES):
        raise SubscriptionError("Unsupported push service")
    try:
        key, secret = b64url_decode(p256dh), b64url_decode(auth)
    except ValueError as exc:
        raise SubscriptionError("Invalid subscription keys") from exc
    if len(key) != 65 or key[0] != 4 or len(secret) != 16:
        raise SubscriptionError("Invalid subscription keys")


@dataclass
class Vapid:
    private_key: ec.EllipticCurvePrivateKey

    @classmethod
    def generate(cls) -> "Vapid":
        return cls(ec.generate_private_key(ec.SECP256R1()))

    @classmethod
    def from_string(cls, value: str) -> "Vapid":
        """A PEM private key, or the raw 32-byte private number in base64url."""
        value = value.strip()
        if value.startswith("-----BEGIN"):
            key = serialization.load_pem_private_key(value.encode(), password=None)
            if not isinstance(key, ec.EllipticCurvePrivateKey):
                raise ValueError("VAPID key must be an EC P-256 key")
            return cls(key)
        return cls(ec.derive_private_key(int.from_bytes(b64url_decode(value), "big"), ec.SECP256R1()))

    def private_string(self) -> str:
        return b64url(self.private_key.private_numbers().private_value.to_bytes(32, "big"))

    @property
    def public_key(self) -> str:
        """Uncompressed public point, base64url: the browser's `applicationServerKey`."""
        raw = self.private_key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
        return b64url(raw)

    def authorization(self, endpoint: str, subject: str, ttl: int = 12 * 3600) -> str:
        parts = urlsplit(endpoint)
        header = b64url(json.dumps({"typ": "JWT", "alg": "ES256"}).encode())
        claims = b64url(json.dumps({
            "aud": f"{parts.scheme}://{parts.netloc}", "exp": int(time.time()) + ttl, "sub": subject,
        }).encode())
        signing_input = f"{header}.{claims}".encode()
        der = self.private_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
        r, s = utils.decode_dss_signature(der)
        sig = b64url(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
        return f"vapid t={header}.{claims}.{sig}, k={self.public_key}"


def encrypt(payload: bytes, p256dh: str, auth: str) -> bytes:
    return http_ece.encrypt(
        payload,
        private_key=ec.generate_private_key(ec.SECP256R1()),
        dh=b64url_decode(p256dh),
        auth_secret=b64url_decode(auth),
        version="aes128gcm",
    )


# --- message text -------------------------------------------------------------

TEXT = {
    "en": {
        "one": {"rent": "New flat for rent", "sale": "New flat for sale"},
        "many": {"rent": "{n} new flats for rent", "sale": "{n} new flats for sale"},
        "studio": "Studio", "bd": "{n} bd", "mo": "/mo", "from": "From {price}",
    },
    "es": {
        "one": {"rent": "Nuevo piso en alquiler", "sale": "Nuevo piso en venta"},
        "many": {"rent": "{n} pisos nuevos en alquiler", "sale": "{n} pisos nuevos en venta"},
        "studio": "Estudio", "bd": "{n} hab.", "mo": "/mes", "from": "Desde {price}",
    },
}


def _eur(value: float) -> str:
    return f"{round(value):,}".replace(",", ".") + " €"


def build_message(operation: str, listings: list[StoredListing], lang: str, query: SearchQuery | None = None) -> dict:
    tx = TEXT.get(lang, TEXT["en"])
    per_month = tx["mo"] if operation == "rent" else ""
    if len(listings) == 1:
        l = listings[0]
        bits = []
        if l.price is not None:
            bits.append(_eur(l.price) + per_month)
        if l.bedrooms is not None:
            bits.append(tx["studio"] if l.bedrooms == 0 else tx["bd"].format(n=l.bedrooms))
        if l.size_m2:
            bits.append(f"{round(l.size_m2)} m²")
        if l.neighborhood or l.district:
            bits.append(l.neighborhood or l.district)
        body = " · ".join(bits) or l.title
        return {"title": tx["one"][operation], "body": body, "url": f"/?listing={l.id}",
                "image": l.images[0] if l.images else None, "tag": f"listing-{l.id}"}
    prices = [l.price for l in listings if l.price is not None]
    areas = list(dict.fromkeys(a for l in listings if (a := l.district or l.neighborhood)))
    bits = []
    if prices:
        bits.append(tx["from"].format(price=_eur(min(prices)) + per_month))
    if areas:
        bits.append(", ".join(areas[:SUMMARY_AREAS]) + ("…" if len(areas) > SUMMARY_AREAS else ""))
    # Open the "new in 48h" view with the subscriber's filters, so the list shows what was announced.
    params: list[tuple[str, str]] = [("new", "1")]
    if operation == "sale":
        params.append(("operation", "sale"))
    if query is not None:
        if query.max_price is not None:
            params.append(("max_price", f"{query.max_price:g}"))
        if query.min_bedrooms is not None:
            params.append(("min_bedrooms", str(query.min_bedrooms)))
        params += [("area", a) for a in query.areas]
    url = "/?" + urlencode(params)
    return {"title": tx["many"][operation].format(n=len(listings)), "body": " · ".join(bits), "url": url,
            "tag": f"new-{operation}"}


# --- sending ------------------------------------------------------------------


class PushService:
    def __init__(self, db, subject: str | None = None, client: httpx.AsyncClient | None = None):
        self.db = db
        self._subject = subject
        self._client = client
        configured = os.environ.get("MIRA_FLATS_VAPID_PRIVATE_KEY")
        stored = db.get_kv("vapid_private_key")
        if configured:
            self.vapid = Vapid.from_string(configured)
        elif stored:
            self.vapid = Vapid.from_string(stored)
        else:
            self.vapid = Vapid.generate()
            db.set_kv("vapid_private_key", self.vapid.private_string())

    @property
    def public_key(self) -> str:
        return self.vapid.public_key

    @property
    def subject(self) -> str:
        # Push services (Apple especially) require a real contact for the sender.
        return self._subject or DEFAULT_SUBJECT

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=15)
        return self._client

    async def send(self, sub: dict, message: dict, ttl: int = 24 * 3600) -> bool:
        """Deliver one message. Returns False (and drops the subscription) if it's gone."""
        body = encrypt(json.dumps(message).encode(), sub["p256dh"], sub["auth"])
        headers = {
            "Authorization": self.vapid.authorization(sub["endpoint"], self.subject),
            "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream",
            "TTL": str(ttl),
            "Urgency": "normal",
        }
        try:
            r = await self._http().post(sub["endpoint"], content=body, headers=headers)
        except httpx.HTTPError as exc:
            log.warning("push to %s failed: %s", urlsplit(sub["endpoint"]).hostname, exc)
            return True
        if r.status_code in (404, 410):
            self.db.delete_push_subscription(sub["endpoint"])
            return False
        if r.status_code >= 400:
            log.warning("push to %s: HTTP %s %s", urlsplit(sub["endpoint"]).hostname, r.status_code, r.text[:200])
        return True

    async def new_listings(self, listings: list[StoredListing]) -> int:
        """Tell every subscriber about the new flats that match their filters: at most one
        notification per operation each. Returns pushes sent."""
        subs = self.db.list_push_subscriptions()
        if not subs or not listings:
            return 0
        by_op: dict[str, list[StoredListing]] = {}
        for l in listings:
            by_op.setdefault(l.operation, []).append(l)
        gate = asyncio.Semaphore(PARALLEL_SENDS)

        async def one(sub: dict, message: dict) -> bool:
            async with gate:
                return await self.send(sub, message)

        sent = 0
        for operation, group in by_op.items():
            cache: dict[tuple, dict] = {}  # subscribers with the same matches and language share a message
            jobs = []
            for sub in subs:
                filters: PushFilters = sub["filters"]
                if operation not in filters.operations:
                    continue
                query = filters.query(operation)
                hits = [l for l in group if matches(l, query)]
                if not hits:
                    continue
                key = (sub["lang"], tuple(l.id for l in hits), query.model_dump_json())
                if key not in cache:
                    cache[key] = build_message(operation, hits, sub["lang"], query)
                jobs.append(one(sub, cache[key]))
            for res in await asyncio.gather(*jobs, return_exceptions=True):
                if isinstance(res, BaseException):
                    log.warning("push failed: %s", res)
                elif res:
                    sent += 1
            subs = self.db.list_push_subscriptions()  # drop the ones that turned out to be gone
        log.info("push: %d new listings, %d notifications sent", len(listings), sent)
        return sent
