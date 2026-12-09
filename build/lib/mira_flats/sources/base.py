from __future__ import annotations

import hashlib
from typing import Protocol
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from ..models import Listing, SearchQuery


class Source(Protocol):
    name: str

    async def fetch(self, query: SearchQuery) -> list[Listing]:
        """Return listings for `query`. May return a superset; the service filters again."""
        ...

    async def aclose(self) -> None: ...


_TRACKING_PARAMS = {"gclid", "fbclid", "mc_cid", "mc_eid", "ref", "xtor"}


def canonical_url(url: str) -> str:
    parts = urlsplit(url)
    query = [
        (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.startswith("utm_") and k not in _TRACKING_PARAMS
    ]
    return urlunsplit((parts.scheme, parts.netloc.lower(), parts.path.rstrip("/") or "/", urlencode(query), ""))


def id_from_url(url: str) -> str:
    return hashlib.sha1(canonical_url(url).encode()).hexdigest()[:16]
