"""Filtering against a SearchQuery and cross-source duplicate detection."""

from __future__ import annotations

import hashlib
import re

from .areas import area_matches, norm
from .models import Listing, SearchQuery

_STREET_PREFIX = re.compile(
    r"^(calle|carrer|c|cl|avenida|avinguda|av|avda|passeig|paseo|pg|pso|placa|plaza|pl|ronda|rbla|rambla|via|travessera|travesera)\s+(de(l| la| les| los)?\s+|d\s+)?"
)


def _street_key(address: str) -> str:
    first = norm(address.split(",")[0])
    return _STREET_PREFIX.sub("", first)


def fingerprint(listing: Listing) -> str:
    """Heuristic key shared by the same flat advertised on several sites.

    Location (≈100 m grid, or normalised street + number) + size bucket + bedrooms.
    Price is deliberately excluded: agencies often advertise the same flat at
    slightly different prices.
    """
    parts: list[str] = [listing.operation]
    if listing.lat is not None and listing.lon is not None:
        parts.append(f"{listing.lat:.3f},{listing.lon:.3f}")
    elif listing.address and re.search(r"\d", listing.address):
        parts.append(_street_key(listing.address))
    else:
        parts.append(f"{listing.source}:{listing.source_id}")  # not enough info to dedupe
    parts.append(str(int(round(listing.size_m2 / 5) * 5)) if listing.size_m2 else "?")
    parts.append(str(listing.bedrooms) if listing.bedrooms is not None else "?")
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:16]


def matches(listing: Listing, q: SearchQuery) -> bool:
    if listing.operation != q.operation:
        return False
    if q.sources and listing.source not in q.sources:
        return False

    def out_of_range(value, lo, hi) -> bool:
        if lo is None and hi is None:
            return False
        if value is None:
            return True  # unknown values don't pass an explicit filter
        return (lo is not None and value < lo) or (hi is not None and value > hi)

    if out_of_range(listing.price, q.min_price, q.max_price):
        return False
    if out_of_range(listing.size_m2, q.min_size, q.max_size):
        return False
    if out_of_range(listing.bedrooms, q.min_bedrooms, q.max_bedrooms):
        return False
    # Feature flags: only reject when the listing explicitly says otherwise.
    if q.furnished is not None and listing.furnished is not None and listing.furnished != q.furnished:
        return False
    if q.elevator and listing.elevator is False:
        return False
    # Ads for ordinary leases rarely state a length, while seasonal ones have to say what they are:
    # unknown counts as long-term, never as short-term.
    if q.lease_term and q.operation == "rent" and (listing.lease_term or "long") != q.lease_term:
        return False
    if q.areas and not any(
        area_matches(a, neighborhood=listing.neighborhood, district=listing.district, address=listing.address)
        for a in q.areas
    ):
        return False
    return True
