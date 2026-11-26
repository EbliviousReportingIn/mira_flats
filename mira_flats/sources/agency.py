"""Configurable adapter for real-estate agency websites.

Each agency is described in agencies.json. Extraction strategies, in order:
  1. schema.org JSON-LD embedded in the page (many agency CMSs emit it)
  2. CSS selectors for listing cards on the results page (`selectors`)
  3. optionally, the detail page of each listing (`fetch_details`): JSON-LD,
     OpenGraph tags and free-text parsing of the description

Only add agencies whose terms allow automated access; the client honours robots.txt.
"""

from __future__ import annotations

import json
import logging
from typing import Any
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from pydantic import BaseModel, Field

from ..http import BlockedByRobots, PoliteClient
from ..models import Listing, Operation, SearchQuery
from ..parsing import enrich_from_text, parse_bedrooms, parse_number, parse_size
from .base import canonical_url, id_from_url

log = logging.getLogger(__name__)


class CardSelectors(BaseModel):
    card: str = Field(..., description="Selector matching one listing card")
    link: str = "a[href]"
    title: str | None = None
    price: str | None = None
    size: str | None = None
    bedrooms: str | None = None
    address: str | None = None
    neighborhood: str | None = None
    image: str | None = "img"
    features: str | None = Field(None, description="Text blob parsed for m², rooms, lift, furnished")


class AgencyConfig(BaseModel):
    name: str
    search_urls: list[str] = Field(
        ...,
        description="Result-page URLs. Placeholders: {page} {min_price} {max_price} {min_bedrooms} {min_size}",
    )
    operation: Operation = "rent"
    max_pages: int = 1
    contact_email: str | None = None
    contact_phone: str | None = None
    selectors: CardSelectors | None = None
    fetch_details: bool = False
    max_detail_pages: int = 20
    enabled: bool = True


class _BlankDict(dict):
    def __missing__(self, key: str) -> str:
        return ""


def _fmt(value: float | None) -> str:
    return "" if value is None else str(int(value))


# --- JSON-LD --------------------------------------------------------------------

_LISTING_TYPES = {
    "apartment", "house", "singlefamilyresidence", "residence", "accommodation",
    "realestatelisting", "product", "offer", "room", "place",
}


def _types(node: dict) -> set[str]:
    t = node.get("@type", [])
    return {x.lower() for x in (t if isinstance(t, list) else [t]) if isinstance(x, str)}


def _iter_nodes(data: Any):
    if isinstance(data, list):
        for item in data:
            yield from _iter_nodes(item)
    elif isinstance(data, dict):
        if "@graph" in data:
            yield from _iter_nodes(data["@graph"])
        if "itemlist" in _types(data):
            for el in data.get("itemListElement", []):
                if isinstance(el, dict):
                    yield from _iter_nodes(el.get("item", el))
            return
        yield data


def _first(value: Any) -> Any:
    return value[0] if isinstance(value, list) and value else value


def _image_urls(value: Any) -> list[str]:
    out = []
    for item in value if isinstance(value, list) else [value]:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict) and item.get("url"):
            out.append(item["url"])
    return out


def _node_to_fields(node: dict) -> dict:
    fields: dict[str, Any] = {}
    # Listings often nest the property inside offers.itemOffered / mainEntity / about.
    for key in ("mainEntity", "about", "itemOffered"):
        inner = _first(node.get(key))
        if isinstance(inner, dict):
            fields.update({k: v for k, v in _node_to_fields(inner).items() if v not in (None, [], "")})

    if node.get("name"):
        fields["title"] = node["name"]
    if node.get("url"):
        fields["url"] = node["url"]
    if node.get("description"):
        fields["description"] = node["description"]
    if node.get("image"):
        fields["images"] = _image_urls(node["image"])

    floor_size = node.get("floorSize")
    if isinstance(floor_size, dict):
        fields["size_m2"] = parse_number(floor_size.get("value"))
    elif floor_size:
        fields["size_m2"] = parse_size(str(floor_size)) or parse_number(floor_size)

    rooms = node.get("numberOfBedrooms", node.get("numberOfRooms"))
    if isinstance(rooms, dict):
        rooms = rooms.get("value")
    if rooms is not None and parse_number(rooms) is not None:
        fields["bedrooms"] = int(parse_number(rooms))
    baths = node.get("numberOfBathroomsTotal", node.get("numberOfFullBathrooms"))
    if baths is not None and parse_number(baths) is not None:
        fields["bathrooms"] = int(parse_number(baths))

    address = node.get("address")
    if isinstance(address, dict):
        street = address.get("streetAddress")
        locality = address.get("addressLocality")
        fields["address"] = ", ".join(x for x in (street, locality) if x) or None
        fields["municipality"] = locality
    elif isinstance(address, str):
        fields["address"] = address

    geo = node.get("geo")
    if isinstance(geo, dict):
        fields["lat"] = parse_number(geo.get("latitude"))
        fields["lon"] = parse_number(geo.get("longitude"))

    offers = _first(node.get("offers"))
    if isinstance(offers, dict):
        price = offers.get("price")
        if price is None and isinstance(offers.get("priceSpecification"), dict):
            price = offers["priceSpecification"].get("price")
        if price is not None:
            fields["price"] = parse_number(price)
        if isinstance(offers.get("itemOffered"), dict):
            inner = _node_to_fields(offers["itemOffered"])
            for k, v in inner.items():
                fields.setdefault(k, v)
    elif node.get("price") is not None:
        fields["price"] = parse_number(node["price"])

    for feature in node.get("amenityFeature") or []:
        if not isinstance(feature, dict):
            continue
        name = str(feature.get("name", "")).lower()
        value = feature.get("value")
        if isinstance(value, str):
            value = value.lower() not in ("false", "no", "0")
        if any(w in name for w in ("ascensor", "lift", "elevator")):
            fields["elevator"] = bool(value)
        if any(w in name for w in ("amueblado", "moblat", "furnished")):
            fields["furnished"] = bool(value)
    return fields


def extract_jsonld(html: str, base_url: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    results = []
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or script.get_text() or "")
        except json.JSONDecodeError:
            continue
        for node in _iter_nodes(data):
            if not (_types(node) & _LISTING_TYPES):
                continue
            fields = _node_to_fields(node)
            if fields.get("url"):
                fields["url"] = urljoin(base_url, fields["url"])
            results.append(fields)
    return results


# --- CSS selectors / meta ---------------------------------------------------------


def _text(card, selector: str | None) -> str | None:
    if not selector:
        return None
    el = card.select_one(selector)
    return el.get_text(" ", strip=True) if el else None


def extract_cards(html: str, base_url: str, sel: CardSelectors) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    results = []
    for card in soup.select(sel.card):
        link = card if card.name == "a" and card.get("href") else card.select_one(sel.link)
        if link is None or not link.get("href"):
            continue
        title = _text(card, sel.title) or link.get_text(" ", strip=True)
        features = _text(card, sel.features)
        fields: dict[str, Any] = {
            "url": urljoin(base_url, link["href"]),
            "title": title,
            "price": parse_number(_text(card, sel.price)),
            "size_m2": parse_size(_text(card, sel.size) or "") or parse_number(_text(card, sel.size)),
            "bedrooms": parse_bedrooms(_text(card, sel.bedrooms) or ""),
            "address": _text(card, sel.address),
            "neighborhood": _text(card, sel.neighborhood),
        }
        if sel.bedrooms and fields["bedrooms"] is None:
            n = parse_number(_text(card, sel.bedrooms))
            fields["bedrooms"] = int(n) if n is not None else None
        if sel.image:
            img = card.select_one(sel.image)
            src = img and (img.get("src") or img.get("data-src"))
            if src:
                fields["images"] = [urljoin(base_url, src)]
        enrich_from_text(fields, " ".join(x for x in (features, title) if x))
        results.append(fields)
    return results


def extract_detail(html: str, url: str) -> dict:
    """Best-effort extraction from a listing detail page."""
    fields: dict[str, Any] = {}
    for item in extract_jsonld(html, url):
        for k, v in item.items():
            if v not in (None, [], ""):
                fields.setdefault(k, v)
    soup = BeautifulSoup(html, "html.parser")

    def meta(prop: str) -> str | None:
        tag = soup.find("meta", attrs={"property": prop}) or soup.find("meta", attrs={"name": prop})
        return tag.get("content") if tag and tag.get("content") else None

    fields.setdefault("title", meta("og:title") or (soup.title.get_text(strip=True) if soup.title else ""))
    fields.setdefault("description", meta("og:description") or meta("description"))
    if not fields.get("images") and meta("og:image"):
        fields["images"] = [meta("og:image")]
    if fields.get("price") is None:
        fields["price"] = parse_number(meta("product:price:amount"))
    body_text = soup.get_text(" ", strip=True)[:20000]
    enrich_from_text(fields, " ".join(x for x in (fields.get("description"), body_text) if x))
    return fields


def _merge(into: dict, other: dict) -> dict:
    for k, v in other.items():
        if v not in (None, [], "") and into.get(k) in (None, [], ""):
            into[k] = v
    return into


class AgencySource:
    def __init__(self, config: AgencyConfig, client: PoliteClient):
        self.config = config
        self.name = config.name
        self.client = client

    async def aclose(self) -> None:  # the shared client is closed by the service
        pass

    def search_page_urls(self, query: SearchQuery) -> list[str]:
        urls = []
        values = _BlankDict(
            min_price=_fmt(query.min_price),
            max_price=_fmt(query.max_price),
            min_bedrooms=_fmt(query.min_bedrooms),
            min_size=_fmt(query.min_size),
        )
        for template in self.config.search_urls:
            pages = self.config.max_pages if "{page}" in template else 1
            for page in range(1, pages + 1):
                values["page"] = str(page)
                urls.append(template.format_map(values))
        return urls

    async def fetch(self, query: SearchQuery) -> list[Listing]:
        if query.operation != self.config.operation:
            return []
        by_url: dict[str, dict] = {}
        for page_url in self.search_page_urls(query):
            try:
                html = await self.client.get_text(page_url)
            except BlockedByRobots:
                log.warning("[%s] robots.txt disallows %s; skipping", self.name, page_url)
                continue
            found = extract_jsonld(html, page_url)
            if self.config.selectors:
                found += extract_cards(html, page_url, self.config.selectors)
            if not found:
                break  # empty page: stop paginating
            for fields in found:
                if fields.get("url"):
                    key = canonical_url(fields["url"])
                    _merge(by_url.setdefault(key, {}), fields)

        if self.config.fetch_details:
            incomplete = [k for k, f in by_url.items() if f.get("price") is None or f.get("size_m2") is None]
            for key in incomplete[: self.config.max_detail_pages]:
                try:
                    detail = extract_detail(await self.client.get_text(by_url[key]["url"]), by_url[key]["url"])
                except BlockedByRobots:
                    continue
                except Exception as exc:  # one bad page shouldn't sink the run
                    log.warning("[%s] detail page %s failed: %s", self.name, key, exc)
                    continue
                _merge(by_url[key], detail)

        listings = []
        for key, f in by_url.items():
            listings.append(
                Listing(
                    source=self.name,
                    source_id=id_from_url(key),
                    url=f["url"],
                    title=f.get("title") or "",
                    operation=self.config.operation,
                    price=f.get("price"),
                    size_m2=f.get("size_m2"),
                    bedrooms=f.get("bedrooms"),
                    bathrooms=f.get("bathrooms"),
                    address=f.get("address"),
                    neighborhood=f.get("neighborhood"),
                    municipality=f.get("municipality"),
                    lat=f.get("lat"),
                    lon=f.get("lon"),
                    furnished=f.get("furnished"),
                    elevator=f.get("elevator"),
                    description=f.get("description"),
                    images=f.get("images") or [],
                    agency_name=self.name,
                    contact_email=self.config.contact_email,
                    contact_phone=self.config.contact_phone,
                )
            )
        return listings


def load_agency_configs(path: str | None) -> list[AgencyConfig]:
    if not path:
        return []
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except FileNotFoundError:
        return []
    entries = raw.get("agencies", raw) if isinstance(raw, dict) else raw
    return [AgencyConfig.model_validate(e) for e in entries]
