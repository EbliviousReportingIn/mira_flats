"""SQLite persistence. Single-user scale, so a lock around one connection is enough."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from statistics import median

from .areas import district_of
from .matching import fingerprint
from .models import (
    ApplicantProfile,
    Inquiry,
    InquiryEvent,
    Listing,
    NotifyChannels,
    PricePoint,
    PushFilters,
    SavedSearch,
    SavedSearchIn,
    SearchQuery,
    StoredListing,
    VisitSlot,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS listings (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    source_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    operation TEXT NOT NULL,
    price REAL,
    data TEXT NOT NULL,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    UNIQUE (source, source_id)
);
CREATE INDEX IF NOT EXISTS ix_listings_fp ON listings (fingerprint);
CREATE INDEX IF NOT EXISTS ix_listings_op ON listings (operation, active);
CREATE TABLE IF NOT EXISTS price_history (
    listing_id INTEGER NOT NULL REFERENCES listings(id),
    price REAL NOT NULL,
    seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS saved_searches (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    query TEXT NOT NULL,
    notify TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    last_run_at TEXT
);
CREATE TABLE IF NOT EXISTS search_hits (
    search_id INTEGER NOT NULL REFERENCES saved_searches(id) ON DELETE CASCADE,
    fingerprint TEXT NOT NULL,
    notified_at TEXT NOT NULL,
    PRIMARY KEY (search_id, fingerprint)
);
CREATE TABLE IF NOT EXISTS inquiries (
    id INTEGER PRIMARY KEY,
    listing_id INTEGER NOT NULL REFERENCES listings(id),
    status TEXT NOT NULL,
    language TEXT NOT NULL,
    subject TEXT NOT NULL,
    message TEXT NOT NULL,
    recipient TEXT,
    contact_url TEXT NOT NULL,
    visit_slots TEXT NOT NULL DEFAULT '[]',
    visit_at TEXT,
    notes TEXT,
    events TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS push_subscriptions (
    endpoint TEXT PRIMARY KEY,
    p256dh TEXT NOT NULL,
    auth TEXT NOT NULL,
    lang TEXT NOT NULL DEFAULT 'en',
    created_at TEXT NOT NULL,
    filters TEXT
);
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS profile (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    data TEXT NOT NULL
);
"""


def now() -> datetime:
    return datetime.now(timezone.utc)


def _dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


class Database:
    def __init__(self, path: str):
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._lock = threading.RLock()
        with self._lock, self._conn:
            self._conn.executescript(SCHEMA)
            # Columns added after the first release of a table.
            cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(push_subscriptions)")}
            if "filters" not in cols:
                self._conn.execute("ALTER TABLE push_subscriptions ADD COLUMN filters TEXT")

    def close(self) -> None:
        self._conn.close()

    # --- listings -----------------------------------------------------------

    def upsert_listing(self, listing: Listing, seen_at: datetime | None = None) -> tuple[int, str]:
        """Insert or update. Returns (id, 'new' | 'price_changed' | 'updated')."""
        seen_at = seen_at or now()
        ts = seen_at.isoformat()
        if listing.district is None:
            listing = listing.model_copy(update={"district": district_of(listing.neighborhood)})
        fp = fingerprint(listing)
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT id, price, data FROM listings WHERE source = ? AND source_id = ?",
                (listing.source, listing.source_id),
            ).fetchone()
            if row is not None:
                # Keep the earliest publication date we were told: sources drop it on some
                # pages, and relative dates ("hace 3 días") drift a little between runs.
                old = _dt(json.loads(row["data"]).get("published_at"))
                if old and (listing.published_at is None or old < listing.published_at):
                    listing = listing.model_copy(update={"published_at": old})
            data = listing.model_dump_json()
            if row is None:
                cur = self._conn.execute(
                    "INSERT INTO listings (source, source_id, fingerprint, operation, price, data, first_seen, last_seen)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (listing.source, listing.source_id, fp, listing.operation, listing.price, data, ts, ts),
                )
                listing_id, outcome = cur.lastrowid, "new"
            else:
                listing_id = row["id"]
                outcome = "price_changed" if (listing.price is not None and row["price"] != listing.price) else "updated"
                self._conn.execute(
                    "UPDATE listings SET fingerprint = ?, operation = ?, price = ?, data = ?, last_seen = ?, active = 1"
                    " WHERE id = ?",
                    (fp, listing.operation, listing.price, data, ts, listing_id),
                )
            if listing.price is not None and outcome in ("new", "price_changed"):
                self._conn.execute(
                    "INSERT INTO price_history (listing_id, price, seen_at) VALUES (?, ?, ?)",
                    (listing_id, listing.price, ts),
                )
        return listing_id, outcome

    def last_updated(self, operation: str) -> datetime | None:
        with self._lock:
            row = self._conn.execute("SELECT MAX(last_seen) FROM listings WHERE operation = ?", (operation,)).fetchone()
        return _dt(row[0]) if row and row[0] else None

    def expire_stale(self, older_than_days: int) -> int:
        cutoff = (now() - timedelta(days=older_than_days)).isoformat()
        with self._lock, self._conn:
            return self._conn.execute(
                "UPDATE listings SET active = 0 WHERE active = 1 AND last_seen < ?", (cutoff,)
            ).rowcount

    def deactivate_sources(self, sources: set[str]) -> int:
        """Hide the stored listings of these sources. Fetching a listing again brings it back."""
        with self._lock, self._conn:
            return sum(
                self._conn.execute("UPDATE listings SET active = 0 WHERE active = 1 AND source = ?", (s,)).rowcount
                for s in sources
            )

    def _row_to_listing(self, row: sqlite3.Row) -> StoredListing:
        history = [
            PricePoint(price=r["price"], seen_at=_dt(r["seen_at"]))
            for r in self._conn.execute(
                "SELECT price, seen_at FROM price_history WHERE listing_id = ? ORDER BY seen_at", (row["id"],)
            )
        ]
        base = json.loads(row["data"])
        price, size = base.get("price"), base.get("size_m2")
        return StoredListing(
            **base,
            id=row["id"],
            fingerprint=row["fingerprint"],
            first_seen=_dt(row["first_seen"]),
            last_seen=_dt(row["last_seen"]),
            active=bool(row["active"]),
            price_history=history,
            eur_per_m2=round(price / size, 2) if price and size else None,
        )

    def get_listing(self, listing_id: int) -> StoredListing | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM listings WHERE id = ?", (listing_id,)).fetchone()
            return self._row_to_listing(row) if row else None

    def active_listings(self, operation: str) -> list[StoredListing]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM listings WHERE operation = ? AND active = 1", (operation,)
            ).fetchall()
            return [self._row_to_listing(r) for r in rows]

    @staticmethod
    def district_medians(listings: list[StoredListing]) -> dict[str, float]:
        per: dict[str, list[float]] = {}
        for l in listings:
            if l.eur_per_m2 and l.district:
                per.setdefault(l.district, []).append(l.eur_per_m2)
        return {d: round(median(v), 2) for d, v in per.items() if len(v) >= 3}

    def first_appearances(self, listing_ids: list[int]) -> list[StoredListing]:
        """Of these newly inserted listings, the flats not on the site before (one per fingerprint).

        A flat already listed by another source gets a new row too, but isn't new to visitors.
        """
        if not listing_ids:
            return []
        out: dict[str, StoredListing] = {}
        first_new = min(listing_ids)
        with self._lock:
            for listing_id in sorted(set(listing_ids)):
                row = self._conn.execute("SELECT * FROM listings WHERE id = ?", (listing_id,)).fetchone()
                if row is None or not row["active"] or row["fingerprint"] in out:
                    continue
                older = self._conn.execute(
                    "SELECT 1 FROM listings WHERE fingerprint = ? AND id < ? LIMIT 1", (row["fingerprint"], first_new)
                ).fetchone()
                if older is None:
                    out[row["fingerprint"]] = self._row_to_listing(row)
        return list(out.values())

    def has_listings(self, operation: str) -> bool:
        with self._lock:
            return self._conn.execute("SELECT 1 FROM listings WHERE operation = ? LIMIT 1", (operation,)).fetchone() is not None

    # --- key/value settings -------------------------------------------------

    def get_kv(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_kv(self, key: str, value: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    # --- browser push subscriptions -------------------------------------------

    @staticmethod
    def _row_to_push(row: sqlite3.Row) -> dict:
        d = dict(row)
        d["filters"] = PushFilters.model_validate_json(d["filters"]) if d.get("filters") else PushFilters()
        return d

    def get_push_subscription(self, endpoint: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT endpoint, p256dh, auth, lang, filters FROM push_subscriptions WHERE endpoint = ?", (endpoint,)
            ).fetchone()
        return self._row_to_push(row) if row else None

    def save_push_subscription(
        self,
        endpoint: str,
        p256dh: str,
        auth: str,
        lang: str | None,
        max_count: int,
        filters: PushFilters | None = None,
    ) -> bool:
        """Insert or update. lang / filters None keep the stored ones (or English / everything).

        Returns False if the table is full and this is a new endpoint."""
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT lang, filters FROM push_subscriptions WHERE endpoint = ?", (endpoint,)
            ).fetchone()
            exists = row is not None
            lang = lang or (row["lang"] if row else "en")
            filters_json = filters.model_dump_json() if filters is not None else (row["filters"] if row else None)
            if not exists and self._conn.execute("SELECT COUNT(*) FROM push_subscriptions").fetchone()[0] >= max_count:
                return False
            self._conn.execute(
                "INSERT INTO push_subscriptions (endpoint, p256dh, auth, lang, created_at, filters)"
                " VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(endpoint) DO UPDATE SET p256dh = excluded.p256dh,"
                " auth = excluded.auth, lang = excluded.lang, filters = excluded.filters",
                (endpoint, p256dh, auth, lang, now().isoformat(), filters_json),
            )
        return True

    def delete_push_subscription(self, endpoint: str) -> bool:
        with self._lock, self._conn:
            return self._conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,)).rowcount > 0

    def list_push_subscriptions(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT endpoint, p256dh, auth, lang, filters FROM push_subscriptions").fetchall()
        return [self._row_to_push(r) for r in rows]

    # --- saved searches -----------------------------------------------------

    def _row_to_search(self, row: sqlite3.Row) -> SavedSearch:
        return SavedSearch(
            id=row["id"],
            name=row["name"],
            query=SearchQuery.model_validate_json(row["query"]),
            notify=NotifyChannels.model_validate_json(row["notify"]),
            active=bool(row["active"]),
            created_at=_dt(row["created_at"]),
            last_run_at=_dt(row["last_run_at"]),
        )

    def create_search(self, s: SavedSearchIn) -> SavedSearch:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT INTO saved_searches (name, query, notify, created_at) VALUES (?, ?, ?, ?)",
                (s.name, s.query.model_dump_json(), s.notify.model_dump_json(), now().isoformat()),
            )
        return self.get_search(cur.lastrowid)

    def get_search(self, search_id: int) -> SavedSearch | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM saved_searches WHERE id = ?", (search_id,)).fetchone()
            return self._row_to_search(row) if row else None

    def list_searches(self, active_only: bool = False) -> list[SavedSearch]:
        sql = "SELECT * FROM saved_searches" + (" WHERE active = 1" if active_only else "") + " ORDER BY id"
        with self._lock:
            return [self._row_to_search(r) for r in self._conn.execute(sql)]

    def delete_search(self, search_id: int) -> bool:
        with self._lock, self._conn:
            return self._conn.execute("DELETE FROM saved_searches WHERE id = ?", (search_id,)).rowcount > 0

    def mark_search_run(self, search_id: int) -> None:
        with self._lock, self._conn:
            self._conn.execute("UPDATE saved_searches SET last_run_at = ? WHERE id = ?", (now().isoformat(), search_id))

    def claim_new_hits(self, search_id: int, fingerprints: list[str]) -> set[str]:
        """Record hits for a search; return the fingerprints not seen before."""
        fresh = set()
        ts = now().isoformat()
        with self._lock, self._conn:
            for fp in dict.fromkeys(fingerprints):
                cur = self._conn.execute(
                    "INSERT OR IGNORE INTO search_hits (search_id, fingerprint, notified_at) VALUES (?, ?, ?)",
                    (search_id, fp, ts),
                )
                if cur.rowcount:
                    fresh.add(fp)
        return fresh

    # --- profile ------------------------------------------------------------

    def get_profile(self) -> ApplicantProfile:
        with self._lock:
            row = self._conn.execute("SELECT data FROM profile WHERE id = 1").fetchone()
        return ApplicantProfile.model_validate_json(row["data"]) if row else ApplicantProfile()

    def save_profile(self, profile: ApplicantProfile) -> ApplicantProfile:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO profile (id, data) VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET data = excluded.data",
                (profile.model_dump_json(),),
            )
        return profile

    # --- inquiries ----------------------------------------------------------

    def _row_to_inquiry(self, row: sqlite3.Row) -> Inquiry:
        return Inquiry(
            id=row["id"],
            listing_id=row["listing_id"],
            status=row["status"],
            language=row["language"],
            subject=row["subject"],
            message=row["message"],
            recipient=row["recipient"],
            contact_url=row["contact_url"],
            visit_slots=[VisitSlot.model_validate(v) for v in json.loads(row["visit_slots"])],
            visit_at=_dt(row["visit_at"]),
            notes=row["notes"],
            events=[InquiryEvent.model_validate(e) for e in json.loads(row["events"])],
            created_at=_dt(row["created_at"]),
            updated_at=_dt(row["updated_at"]),
        )

    def create_inquiry(self, inquiry: dict) -> Inquiry:
        ts = now().isoformat()
        events = [InquiryEvent(at=now(), status=inquiry["status"]).model_dump(mode="json")]
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT INTO inquiries (listing_id, status, language, subject, message, recipient, contact_url,"
                " visit_slots, events, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    inquiry["listing_id"], inquiry["status"], inquiry["language"], inquiry["subject"],
                    inquiry["message"], inquiry.get("recipient"), inquiry["contact_url"],
                    json.dumps([s.model_dump(mode="json") for s in inquiry.get("visit_slots", [])]),
                    json.dumps(events), ts, ts,
                ),
            )
        return self.get_inquiry(cur.lastrowid)

    def get_inquiry(self, inquiry_id: int) -> Inquiry | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM inquiries WHERE id = ?", (inquiry_id,)).fetchone()
            return self._row_to_inquiry(row) if row else None

    def list_inquiries(self, status: str | None = None) -> list[Inquiry]:
        with self._lock:
            if status:
                rows = self._conn.execute("SELECT * FROM inquiries WHERE status = ? ORDER BY id DESC", (status,))
            else:
                rows = self._conn.execute("SELECT * FROM inquiries ORDER BY id DESC")
            return [self._row_to_inquiry(r) for r in rows.fetchall()]

    def save_inquiry(self, inquiry: Inquiry) -> Inquiry:
        inquiry.updated_at = now()
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE inquiries SET status = ?, message = ?, recipient = ?, visit_at = ?, notes = ?, events = ?,"
                " updated_at = ? WHERE id = ?",
                (
                    inquiry.status, inquiry.message, inquiry.recipient,
                    inquiry.visit_at.isoformat() if inquiry.visit_at else None,
                    inquiry.notes,
                    json.dumps([e.model_dump(mode="json") for e in inquiry.events]),
                    inquiry.updated_at.isoformat(), inquiry.id,
                ),
            )
        return inquiry
