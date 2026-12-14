"""Aggregation: fetch from all sources, store, de-duplicate, rank, alert."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

from .areas import district_of
from .config import Settings
from .db import Database
from .matching import matches
from .models import OtherListing, SavedSearch, SearchQuery, StoredListing
from .notify import Notifier
from .sources.base import Source

log = logging.getLogger(__name__)


@dataclass
class SourceResult:
    fetched: int = 0
    new: int = 0
    price_changed: int = 0
    error: str | None = None


@dataclass
class RefreshResult:
    sources: dict[str, SourceResult] = field(default_factory=dict)
    new_listing_ids: list[int] = field(default_factory=list)


def _completeness(l: StoredListing) -> int:
    return sum(x is not None for x in (l.price, l.size_m2, l.bedrooms, l.address, l.lat, l.contact_email))


class ApartmentService:
    def __init__(self, settings: Settings, db: Database, sources: list[Source], notifier: Notifier, push=None):
        self.settings = settings
        self.db = db
        self.sources = sources
        self.notifier = notifier
        self.push = push  # PushService: browser notifications about new flats
        self._refresh_lock = asyncio.Lock()

    async def aclose(self) -> None:
        for s in self.sources:
            await s.aclose()
        if self.push is not None:
            await self.push.aclose()

    async def refresh(self, query: SearchQuery) -> RefreshResult:
        """Pull fresh listings for `query` from every (selected) source into the DB."""
        selected = [s for s in self.sources if not query.sources or s.name in query.sources]
        result = RefreshResult()
        async with self._refresh_lock:
            # The very first fetch fills an empty site: that's not news worth a notification.
            had_listings = {op: self.db.has_listings(op) for op in ("rent", "sale")}
            fetched = await asyncio.gather(*(s.fetch(query) for s in selected), return_exceptions=True)
            for source, listings in zip(selected, fetched):
                sr = result.sources.setdefault(source.name, SourceResult())
                if isinstance(listings, BaseException):
                    log.exception("source %s failed", source.name, exc_info=listings)
                    sr.error = f"{type(listings).__name__}: {listings}"
                    continue
                sr.fetched = len(listings)
                for listing in listings:
                    listing_id, outcome = self.db.upsert_listing(listing)
                    if outcome == "new":
                        sr.new += 1
                        result.new_listing_ids.append(listing_id)
                    elif outcome == "price_changed":
                        sr.price_changed += 1
            self.db.expire_stale(self.settings.stale_after_days)
            fresh = [l for l in self.db.first_appearances(result.new_listing_ids) if had_listings.get(l.operation)]
        if self.push is not None and fresh:
            try:
                await self.push.new_listings(fresh)
            except Exception:
                log.exception("browser notifications failed")
        return result

    def search(self, query: SearchQuery) -> list[StoredListing]:
        """Query stored listings, merging cross-source duplicates into one result."""
        all_active = self.db.active_listings(query.operation)
        for l in all_active:
            l.district = district_of(l.district) or district_of(l.neighborhood) or l.district
        medians = self.db.district_medians(all_active)

        groups: dict[str, list[StoredListing]] = {}
        for l in all_active:
            if matches(l, query):
                groups.setdefault(l.fingerprint, []).append(l)

        results = []
        for group in groups.values():
            # Primary = cheapest, then most complete; others become "also listed on".
            group.sort(key=lambda l: (l.price is None, l.price or 0, -_completeness(l)))
            primary = group[0]
            primary.also_listed_on = [
                OtherListing(id=o.id, source=o.source, url=o.url, price=o.price) for o in group[1:]
            ]
            primary.first_seen = min(l.first_seen for l in group)
            published = [l.published_at for l in group if l.published_at]
            primary.published_at = min(published) if published else None
            primary.district_median_eur_per_m2 = medians.get(primary.district or "")
            results.append(primary)

        def deal(l: StoredListing) -> float:
            if l.eur_per_m2 and l.district_median_eur_per_m2:
                return l.eur_per_m2 / l.district_median_eur_per_m2
            return float("inf")

        sort_keys = {
            "newest": (lambda l: (l.published_at or l.first_seen).timestamp(), True),
            "price_asc": (lambda l: (l.price is None, l.price or 0), False),
            "price_desc": (lambda l: (l.price is not None, l.price or 0), True),
            "eur_per_m2": (lambda l: (l.eur_per_m2 is None, l.eur_per_m2 or 0), False),
            "deal": (deal, False),
        }
        key, reverse = sort_keys[query.sort]
        results.sort(key=key, reverse=reverse)
        return results[: query.limit]

    async def run_saved_search(self, search: SavedSearch, *, refresh: bool = True) -> list[StoredListing]:
        """Refresh, find matches not alerted before, notify. Returns the new matches."""
        if refresh:
            await self.refresh(search.query)
        hits = self.search(search.query.model_copy(update={"limit": 1000}))
        fresh_fps = self.db.claim_new_hits(search.id, [h.fingerprint for h in hits])
        fresh = [h for h in hits if h.fingerprint in fresh_fps]
        self.db.mark_search_run(search.id)
        await self.notifier.new_listings(search.notify, search.name, fresh)
        return fresh

    async def run_all_saved_searches(self) -> dict[int, int]:
        out = {}
        for search in self.db.list_searches(active_only=True):
            try:
                out[search.id] = len(await self.run_saved_search(search))
            except Exception:
                log.exception("saved search %s failed", search.id)
        return out
