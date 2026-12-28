"""Idealista via its official REST API (https://developers.idealista.com).

Idealista's terms forbid scraping the website and it is protected by anti-bot
systems, so this adapter only uses the API. Access is granted on request; the
default quota is small (on the order of 100 requests/month, 1 request/second),
so keep `max_pages` low and poll infrequently.
"""

from __future__ import annotations

import logging
import time

import httpx

from ..models import Listing, SearchQuery
from ..parsing import parse_lease_term

log = logging.getLogger(__name__)

BARCELONA_CENTER = "41.3874,2.1686"  # Plaça de Catalunya


class IdealistaSource:
    name = "idealista"
    TOKEN_URL = "https://api.idealista.com/oauth/token"
    SEARCH_URL = "https://api.idealista.com/3.5/es/search"

    def __init__(
        self,
        api_key: str,
        api_secret: str,
        *,
        max_pages: int = 1,
        distance_m: int = 7000,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._auth = (api_key, api_secret)
        self.max_pages = max_pages
        self.distance_m = distance_m
        self._client = httpx.AsyncClient(timeout=30, transport=transport)
        self._token: str | None = None
        self._token_expires = 0.0

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _get_token(self) -> str:
        if self._token and time.monotonic() < self._token_expires - 60:
            return self._token
        r = await self._client.post(
            self.TOKEN_URL,
            auth=self._auth,
            data={"grant_type": "client_credentials", "scope": "read"},
        )
        r.raise_for_status()
        body = r.json()
        self._token = body["access_token"]
        self._token_expires = time.monotonic() + float(body.get("expires_in", 3600))
        return self._token

    def build_params(self, query: SearchQuery, page: int) -> dict[str, str]:
        params: dict[str, str] = {
            "operation": query.operation,
            "propertyType": "homes",
            "center": BARCELONA_CENTER,
            "distance": str(self.distance_m),
            "locale": "en",
            "maxItems": "50",
            "numPage": str(page),
            "order": "publicationDate",
            "sort": "desc",
        }
        for api_name, value in (
            ("minPrice", query.min_price),
            ("maxPrice", query.max_price),
            ("minSize", query.min_size),
            ("maxSize", query.max_size),
        ):
            if value is not None:
                params[api_name] = str(int(value))
        if query.min_bedrooms is not None or query.max_bedrooms is not None:
            # API accepts a list of 0..4 where 4 means "4 or more"
            lo = max(0, min(query.min_bedrooms or 0, 4))
            hi = max(lo, min(4 if query.max_bedrooms is None else query.max_bedrooms, 4))
            params["bedrooms"] = ",".join(str(n) for n in range(lo, hi + 1))
        if query.furnished:
            params["furnished"] = "furnished"
        if query.elevator:
            params["elevator"] = "true"
        return params

    async def fetch(self, query: SearchQuery) -> list[Listing]:
        token = await self._get_token()
        listings: list[Listing] = []
        for page in range(1, self.max_pages + 1):
            r = await self._client.post(
                self.SEARCH_URL,
                headers={"Authorization": f"Bearer {token}"},
                data=self.build_params(query, page),
            )
            r.raise_for_status()
            body = r.json()
            for element in body.get("elementList", []):
                listing = self.to_listing(element, query.operation)
                if listing.municipality and listing.municipality.lower() != "barcelona":
                    continue  # the radius also catches L'Hospitalet, Esplugues...
                listings.append(listing)
            if page >= int(body.get("totalPages", 1) or 1):
                break
        return listings

    @staticmethod
    def to_listing(el: dict, operation: str) -> Listing:
        contact = el.get("contactInfo") or {}
        phone = (contact.get("phone1") or {}).get("phoneNumber")
        texts = el.get("suggestedTexts") or {}
        rooms = el.get("rooms")
        detailed = (el.get("detailedType") or {}).get("typology", "")
        if rooms is None and detailed == "studio":
            rooms = 0
        return Listing(
            source="idealista",
            source_id=str(el["propertyCode"]),
            url=el.get("url") or f"https://www.idealista.com/inmueble/{el['propertyCode']}/",
            title=texts.get("title") or el.get("address") or "",
            operation=el.get("operation", operation) if el.get("operation") in ("rent", "sale") else operation,
            price=el.get("price"),
            size_m2=el.get("size"),
            bedrooms=rooms,
            bathrooms=el.get("bathrooms"),
            floor=str(el["floor"]) if el.get("floor") is not None else None,
            address=el.get("address"),
            neighborhood=el.get("neighborhood"),
            district=el.get("district"),
            municipality=el.get("municipality"),
            lat=el.get("latitude"),
            lon=el.get("longitude"),
            elevator=el.get("hasLift"),
            lease_term=(parse_lease_term(texts.get("title")) or parse_lease_term(el.get("description")))
            if operation == "rent"
            else None,
            description=el.get("description"),
            images=[el["thumbnail"]] if el.get("thumbnail") else [],
            agency_name=contact.get("commercialName") or contact.get("contactName"),
            contact_phone=phone,
        )
