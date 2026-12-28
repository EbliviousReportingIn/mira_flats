"""Configurable adapter for real-estate agency websites.

Each agency is described in agencies.json. Extraction strategies:
  1. schema.org JSON-LD embedded in the page (many agency CMSs emit it)
  2. JSON the site embeds for its own front end (`embedded_json`), e.g. Next.js'
     __NEXT_DATA__ script or a Vue component's props attribute
  3. CSS selectors for listing cards on the results page (`selectors`)
  4. optionally, the detail page of each listing (`fetch_details`): JSON-LD,
     OpenGraph tags and free-text parsing of the description

Only add agencies whose terms allow automated access; the client honours robots.txt.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup
from pydantic import BaseModel, Field

from ..areas import norm
from ..http import BlockedByRobots, PoliteClient
from ..models import LeaseTerm, Listing, Operation, SearchQuery
from ..parsing import enrich_from_text, parse_bedrooms, parse_date, parse_lease_term, parse_number, parse_size
from .base import canonical_url, id_from_url

log = logging.getLogger(__name__)


class CardSelectors(BaseModel):
    card: str = Field(..., description="Selector matching one listing card")
    link: str = "a[href]"
    title: str | None = Field(None, description="Default: the card's first heading, else the link text")
    price: str | None = Field(None, description="Default: the first euro amount in the card text")
    size: str | None = None
    bedrooms: str | None = None
    bathrooms: str | None = None
    address: str | None = None
    neighborhood: str | None = Field(None, description="Location text; a district or barri is found inside it")
    image: str | None = Field("img", description="Element whose src, data-src or data-bg is the photo")
    published: str | None = Field(
        None, description="Element with the publication date ('hace 3 días', '12/11/2026'; a datetime attribute wins)"
    )
    features: str | None = Field(
        None, description="Elements whose text is parsed for m², rooms, lift, furnished (all matches). Default: the whole card"
    )


class FieldSpec(BaseModel):
    path: str | list[str] = Field(..., description="Path(s) into the item; the first non-empty one wins")
    split: str | None = Field(None, description="Split the value on this separator…")
    index: int = Field(-1, description="…and keep this part (default: the last)")
    true_only: bool = Field(False, description="For flags: a falsy value means 'unknown', not 'no'")
    prefix: str | None = Field(None, description="Prepended to the value (e.g. a CDN base for images)")


class EmbeddedJson(BaseModel):
    """Listings embedded as JSON in the page.

    Paths are dotted: `zone.description`, `images.0.url`, and
    `features[name=bedrooms].value` picks the list entry whose `name` is `bedrooms`.
    """

    selector: str = Field(..., description="CSS selector for the element(s) holding JSON")
    attribute: str | None = Field(None, description="Read JSON from this attribute instead of the element text")
    items_path: str | None = Field(None, description="Path to the list of listings; omit when each element is one listing")
    fields: dict[str, str | list[str] | FieldSpec] = Field(
        ..., description="Listing field (id, url, title, price, size_m2, bedrooms, …, image, published_at) -> path"
    )
    link_pattern: str | None = Field(
        None, description="Regex with {id}: take the detail URL from the page link that matches, when the JSON has none"
    )
    include: dict[str, list[Any]] = Field(default_factory=dict, description="Keep only items whose path value is listed")


class SearchUrl(BaseModel):
    url: str
    operation: Operation | None = None
    require_text: dict[str, str] = Field(
        default_factory=dict, description="Like the agency-level require_text, for listings found on this URL only"
    )


class AgencyConfig(BaseModel):
    name: str
    search_urls: list[str | SearchUrl] = Field(
        ...,
        description="Result-page URLs (or {url, operation}). Placeholders: {page} {min_price} {max_price} {min_bedrooms} {min_size}",
    )
    operation: Operation = Field("rent", description="Default operation for search_urls given as plain strings")
    max_pages: int = 1
    lease_term: LeaseTerm | None = Field(
        None, description="What the agency's rentals are unless a listing says otherwise: short (1-11 months) or long (12+)"
    )
    contact_email: str | None = None
    contact_phone: str | None = None
    selectors: CardSelectors | None = None
    embedded_json: EmbeddedJson | None = None
    require_text: dict[str, str] = Field(
        default_factory=dict,
        description="Keep only listings whose field contains this text, e.g. {\"neighborhood\": \"Barcelona\"} "
        "to drop the nearby-towns suggestions some sites mix into results",
    )
    fetch_details: bool = False
    max_detail_pages: int = 20
    enabled: bool = True


MAX_MONTHLY_RENT = 100_000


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
    for key in ("datePosted", "datePublished", "dateCreated"):
        published = parse_date(_first(node.get(key)))
        if published:
            fields["published_at"] = published
            break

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
    if el is None:
        return None
    # Collapse whitespace and drop separators sites leave around labels ("Eixample ·", "Clot  . C")
    text = re.sub(r"\s+", " ", el.get_text(" ", strip=True))
    text = re.sub(r"\s+([.,·•|])(?=\s|$)", r"\1", text)
    return text.strip(" ·•|,-–") or None


_AMOUNT = r"\d{1,3}(?:[.,\s\u00a0]\d{3})+(?:,\s?\d{1,2})?|\d+(?:[.,]\s?\d{1,2})?"
_EURO_AMOUNT = re.compile(rf"({_AMOUNT})\s?€|€\s?({_AMOUNT})")
_CSS_URL = re.compile(r"url\(['\"]?([^'\")]+)")


def _image_src(el) -> str | None:
    for attr in ("data-lazy-src", "data-src", "data-bg", "src"):
        value = el.get(attr)
        if value and not value.startswith("data:"):
            return value
    m = _CSS_URL.search(el.get("style") or "")
    return m.group(1) if m else None


def _count(card, selector: str | None) -> int | None:
    text = _text(card, selector)
    n = parse_number(text) if text else None
    return int(n) if n is not None else None


def extract_cards(html: str, base_url: str, sel: CardSelectors) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    results = []
    for card in soup.select(sel.card):
        link = card if card.name == "a" and card.get("href") else card.select_one(sel.link)
        if link is None or not link.get("href"):
            continue
        card_text = card.get_text(" ", strip=True)
        heading = card.find(["h2", "h3", "h4"])
        title = _text(card, sel.title) or (heading.get_text(" ", strip=True) if heading else "") or link.get_text(" ", strip=True)
        if sel.features:
            features = " | ".join(el.get_text(" ", strip=True) for el in card.select(sel.features))
        else:
            features = card_text
        if sel.price:
            price = parse_number(_text(card, sel.price))
        else:
            m = _EURO_AMOUNT.search(card_text)
            price = parse_number(m.group(1) or m.group(2)) if m else None
        fields: dict[str, Any] = {
            "url": urljoin(base_url, link["href"]),
            "title": title,
            "price": price,
            "size_m2": parse_size(_text(card, sel.size) or "") or parse_number(_text(card, sel.size)),
            "bedrooms": parse_bedrooms(_text(card, sel.bedrooms) or "") if sel.bedrooms else None,
            "bathrooms": _count(card, sel.bathrooms),
            "address": _text(card, sel.address),
            "neighborhood": _text(card, sel.neighborhood),
            "lease_term": parse_lease_term(title) or parse_lease_term(card_text),
        }
        if sel.published:
            el = card.select_one(sel.published)
            if el is not None:
                fields["published_at"] = parse_date(el.get("datetime") or el.get("content") or el.get_text(" ", strip=True))
        if sel.bedrooms and fields["bedrooms"] is None:
            fields["bedrooms"] = _count(card, sel.bedrooms)
        if sel.image:
            img = card.select_one(sel.image)
            src = _image_src(img) if img else None
            if src:
                fields["images"] = [urljoin(base_url, src)]
        enrich_from_text(fields, " | ".join(x for x in (features, title) if x))
        results.append(fields)
    return results


_PATH_FILTER = re.compile(r"^(?P<key>[^\[]+)\[(?P<fk>[^=\]]+)=(?P<fv>[^\]]*)\]$")


def get_path(data: Any, path: str) -> Any:
    cur = data
    for part in path.split("."):
        if cur is None:
            return None
        m = _PATH_FILTER.match(part)
        if m:
            seq = cur.get(m["key"]) if isinstance(cur, dict) else None
            cur = next((x for x in seq or [] if isinstance(x, dict) and str(x.get(m["fk"])) == m["fv"]), None)
        elif isinstance(cur, list):
            cur = cur[int(part)] if part.lstrip("-").isdigit() and -len(cur) <= int(part) < len(cur) else None
        elif isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
    return cur


def _strip_html(value: str) -> str:
    return BeautifulSoup(value, "html.parser").get_text(" ", strip=True) if "<" in value else value.strip()


_NUMERIC = {"price", "size_m2", "bedrooms", "bathrooms", "lat", "lon"}
_FLAGS = {"elevator", "furnished"}


def _field_value(item: Any, name: str, spec: str | list[str] | FieldSpec) -> Any:
    if not isinstance(spec, FieldSpec):
        spec = FieldSpec(path=spec)
    value = None
    for path in [spec.path] if isinstance(spec.path, str) else spec.path:
        value = get_path(item, path)
        if value not in (None, "", []):
            break
    if value in (None, "", []):
        return None
    if isinstance(value, str):
        value = _strip_html(value)
        if spec.split:
            parts = [p.strip() for p in value.split(spec.split)]
            value = parts[spec.index] if -len(parts) <= spec.index < len(parts) else None
    if name in _NUMERIC:
        number = parse_number(value) if not isinstance(value, bool) else None
        if number is None:
            return None
        return int(number) if name in ("bedrooms", "bathrooms") else number
    if name == "published_at":
        return parse_date(value)
    if name in _FLAGS:
        if isinstance(value, str):
            truthy = value.lower() not in ("0", "false", "no", "")
        else:
            truthy = bool(value)
        return True if truthy else (None if spec.true_only else False)
    value = str(value)
    return f"{spec.prefix}{value}" if spec.prefix and not value.startswith(("http://", "https://")) else value


def extract_embedded_json(html: str, base_url: str, cfg: EmbeddedJson) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    for template in soup.find_all("template"):
        template.unwrap()  # Vue/Alpine sites put their data components inside <template>, which CSS selection skips
    hrefs = [a["href"] for a in soup.find_all("a", href=True)]
    results = []
    for el in soup.select(cfg.selector):
        raw = el.get(cfg.attribute) if cfg.attribute else el.string or el.get_text()
        try:
            data = json.loads(raw or "")
        except json.JSONDecodeError:
            log.warning("embedded JSON in %s (%s) is not valid JSON", base_url, cfg.selector)
            continue
        items = get_path(data, cfg.items_path) if cfg.items_path else data
        for item in items if isinstance(items, list) else [items]:
            if not isinstance(item, dict):
                continue
            if any(get_path(item, path) not in allowed for path, allowed in cfg.include.items()):
                continue
            fields = {name: _field_value(item, name, spec) for name, spec in cfg.fields.items()}
            item_id = fields.pop("id", None)
            image = fields.pop("image", None)
            if image:
                fields["images"] = [urljoin(base_url, image)]
            if not fields.get("url") and cfg.link_pattern and item_id is not None:
                pattern = re.compile(cfg.link_pattern.replace("{id}", re.escape(str(item_id))))
                fields["url"] = next((h for h in hrefs if pattern.search(h)), None)
            if not fields.get("url"):
                continue
            fields["url"] = urljoin(base_url, fields["url"])
            enrich_from_text(fields, fields.get("title"))
            results.append({k: v for k, v in fields.items() if v is not None})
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
    if fields.get("published_at") is None:
        fields["published_at"] = parse_date(meta("article:published_time") or meta("og:published_time"))
    body_text = soup.get_text(" ", strip=True)[:20000]
    enrich_from_text(fields, " ".join(x for x in (fields.get("description"), body_text) if x))
    return fields


def _merge(into: dict, other: dict) -> dict:
    for k, v in other.items():
        if v not in (None, [], "") and into.get(k) in (None, [], ""):
            into[k] = v
    return into


def _has_text(fields: dict, required: dict[str, str]) -> bool:
    return all(norm(needle) in norm(str(fields.get(field) or "")) for field, needle in required.items())


def _lease_term(fields: dict, default: str | None) -> str | None:
    """What the listing itself says wins over the agency's default."""
    return (
        parse_lease_term(fields.get("title"))
        or fields.get("lease_term")
        or parse_lease_term(fields.get("description"))
        or default
    )


class AgencySource:
    def __init__(self, config: AgencyConfig, client: PoliteClient):
        self.config = config
        self.name = config.name
        self.client = client

    async def aclose(self) -> None:  # the shared client is closed by the service
        pass

    def search_page_urls(self, query: SearchQuery) -> list[list[str]]:
        """Result-page URLs for the query's operation, one list (page 1, 2, …) per search URL."""
        return [urls for urls, _ in self._search_groups(query)]

    def _search_groups(self, query: SearchQuery) -> list[tuple[list[str], dict[str, str]]]:
        groups = []
        values = _BlankDict(
            min_price=_fmt(query.min_price),
            max_price=_fmt(query.max_price),
            min_bedrooms=_fmt(query.min_bedrooms),
            min_size=_fmt(query.min_size),
        )
        for entry in self.config.search_urls:
            if isinstance(entry, str):
                entry = SearchUrl(url=entry)
            if (entry.operation or self.config.operation) != query.operation:
                continue
            pages = self.config.max_pages if "{page}" in entry.url else 1
            urls = []
            for page in range(1, pages + 1):
                values["page"] = str(page)
                urls.append(entry.url.format_map(values))
            groups.append((urls, entry.require_text))
        return groups

    def extract_page(self, html: str, page_url: str) -> list[dict]:
        found = extract_jsonld(html, page_url)
        if self.config.embedded_json:
            found += extract_embedded_json(html, page_url, self.config.embedded_json)
        if self.config.selectors:
            found += extract_cards(html, page_url, self.config.selectors)
        return found

    async def fetch(self, query: SearchQuery) -> list[Listing]:
        by_url: dict[str, dict] = {}
        for pages, required in self._search_groups(query):
            seen_on_previous_page: set[str] = set()
            for page_number, page_url in enumerate(pages, start=1):
                try:
                    html = await self.client.get_text(page_url)
                except BlockedByRobots:
                    log.warning("[%s] robots.txt disallows %s; skipping", self.name, page_url)
                    break
                except httpx.HTTPStatusError as exc:
                    if page_number > 1 and exc.response.status_code == 404:
                        break  # ran past the last page
                    raise
                keys = set()
                for fields in self.extract_page(html, page_url):
                    if required and not _has_text(fields, required):
                        continue
                    if fields.get("url"):
                        key = canonical_url(fields["url"])
                        keys.add(key)
                        _merge(by_url.setdefault(key, {}), fields)
                if not keys or keys == seen_on_previous_page:
                    break  # empty page, or the site ignores the page number
                seen_on_previous_page = keys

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
            if f.get("price") is None and f.get("size_m2") is None and f.get("bedrooms") is None:
                continue  # not a listing (e.g. the agency's own schema.org record) or nothing usable
            if query.operation == "rent" and (f.get("price") or 0) > MAX_MONTHLY_RENT:
                continue  # a sale price that ended up in the rental results
            if not _has_text(f, self.config.require_text):
                continue
            listings.append(
                Listing(
                    source=self.name,
                    source_id=id_from_url(key),
                    url=f["url"],
                    title=f.get("title") or "",
                    operation=query.operation,
                    price=f.get("price"),
                    size_m2=f.get("size_m2"),
                    bedrooms=f.get("bedrooms"),
                    bathrooms=f.get("bathrooms"),
                    address=f.get("address"),
                    neighborhood=f.get("neighborhood"),
                    district=f.get("district"),
                    municipality=f.get("municipality"),
                    lat=f.get("lat"),
                    lon=f.get("lon"),
                    furnished=f.get("furnished"),
                    elevator=f.get("elevator"),
                    lease_term=_lease_term(f, self.config.lease_term) if query.operation == "rent" else None,
                    description=f.get("description"),
                    images=f.get("images") or [],
                    published_at=f.get("published_at"),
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
