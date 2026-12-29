"""Wiring + FastAPI HTTP API. Run with: uvicorn mira_flats.app:app"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from dataclasses import asdict
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query, Response
from fastapi.responses import FileResponse, HTMLResponse

from .areas import DISTRICTS
from .booking import TRANSITIONS, BookingError, BookingService
from .config import Settings
from .db import Database, now
from .http import PoliteClient
from .models import (
    ApplicantProfile,
    Inquiry,
    InquiryIn,
    InquiryStatus,
    InquiryUpdate,
    PushSubscriptionIn,
    PushUnsubscribe,
    SavedSearch,
    SavedSearchIn,
    SearchQuery,
    StoredListing,
)
from .notify import Mailer, Notifier
from .push import MAX_SUBSCRIPTIONS, PushService, SubscriptionError, validate_subscription
from .service import ApartmentService
from .sources.agency import AgencySource, load_agency_configs
from .sources.base import Source
from .sources.idealista import IdealistaSource

log = logging.getLogger("mira_flats")
STATIC_DIR = Path(__file__).parent / "static"


def build_sources(settings: Settings) -> list[Source]:
    sources: list[Source] = []
    if settings.idealista_api_key and settings.idealista_api_secret:
        sources.append(
            IdealistaSource(
                settings.idealista_api_key, settings.idealista_api_secret, max_pages=settings.idealista_max_pages
            )
        )
    agencies = [a for a in load_agency_configs(settings.agencies_file) if a.enabled]
    if agencies:
        client = PoliteClient(
            settings.user_agent,
            min_interval=settings.min_request_interval,
            respect_robots=settings.respect_robots,
        )
        sources += [AgencySource(cfg, client) for cfg in agencies]

        class _ClientCloser:  # closes the shared HTTP client on shutdown
            name = "_client"

            async def fetch(self, query):
                return []

            async def aclose(self):
                await client.aclose()

        sources.append(_ClientCloser())
    return sources


class Container:
    def __init__(
        self,
        settings: Settings,
        sources: list[Source] | None = None,
        mailer: Mailer | None = None,
        push_client=None,
    ):
        self.settings = settings
        self.db = Database(settings.db_path)
        # Agencies switched off in the config: what we stored from them must not stay on show.
        self.disabled_sources = {a.name for a in load_agency_configs(settings.agencies_file) if not a.enabled}
        hidden = self.db.deactivate_sources(self.disabled_sources)
        if hidden:
            log.info("hid %d listings from disabled agencies", hidden)
        self.mailer = mailer or Mailer(settings)
        self.push = PushService(self.db, settings.vapid_subject, client=push_client)
        self.service = ApartmentService(
            settings, self.db, build_sources(settings) if sources is None else sources, Notifier(settings, self.mailer),
            push=self.push,
        )
        self.booking = BookingService(self.db, self.mailer)

    async def aclose(self) -> None:
        await self.service.aclose()
        self.db.close()


async def _poll_loop(container: Container) -> None:
    minutes = container.settings.poll_interval_minutes
    while True:
        try:
            counts = await container.service.run_all_saved_searches()
            log.info("polled saved searches: %s", counts)
        except Exception:
            log.exception("poll failed")
        await asyncio.sleep(minutes * 60)


async def _refresh_loop(container: Container) -> None:
    """Keep the listings fresh without anyone pressing "Fetch": rent first, then sale."""
    interval = container.settings.refresh_hours * 3600
    while True:
        for operation in ("rent", "sale"):
            last = container.db.last_updated(operation)
            if last is not None and (now() - last).total_seconds() < interval * 0.9:
                continue  # fetched recently (e.g. just before a restart)
            try:
                result = await container.service.refresh(SearchQuery(operation=operation))
                log.info("scheduled %s refresh: %s", operation,
                         {k: (v.error or v.fetched) for k, v in result.sources.items() if not k.startswith("_")})
            except Exception:
                log.exception("scheduled %s refresh failed", operation)
        await asyncio.sleep(min(interval, 3600))


def create_app(container: Container | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        c = container or Container(Settings.from_env())
        app.state.c = c
        tasks = []
        if c.settings.poll_interval_minutes > 0 and not c.settings.public_mode:
            tasks.append(asyncio.create_task(_poll_loop(c)))
        if c.settings.refresh_hours > 0:
            tasks.append(asyncio.create_task(_refresh_loop(c)))
        yield
        for task in tasks:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        await c.aclose()

    app = FastAPI(
        title="Mira Flats",
        description="Find, track and enquire about apartments in Barcelona (Idealista API + agency websites).",
        version="0.1.0",
        lifespan=lifespan,
    )

    def c() -> Container:
        return app.state.c

    def private_only() -> None:
        """Personal features (profile, inquiries, alerts, fetching) don't exist in public mode."""
        if c().settings.public_mode:
            raise HTTPException(404, "Not available on the public site")

    PRIVATE = [Depends(private_only)]

    def booking_call(fn, *args):
        try:
            return fn(*args)
        except BookingError as exc:
            raise HTTPException(status_code=409 if "cannot" in str(exc) or "only" in str(exc) else 400, detail=str(exc))

    @app.get("/", include_in_schema=False)
    def ui():
        return HTMLResponse((STATIC_DIR / "index.html").read_text(encoding="utf-8"))

    # --- installable app (PWA) -------------------------------------------------

    @app.get("/manifest.webmanifest", include_in_schema=False)
    def manifest():
        return FileResponse(STATIC_DIR / "manifest.webmanifest", media_type="application/manifest+json")

    @app.get("/sw.js", include_in_schema=False)
    def service_worker():
        # Served from the root so it controls the whole site; never cached, so updates land.
        return FileResponse(
            STATIC_DIR / "sw.js", media_type="text/javascript", headers={"Cache-Control": "no-cache"}
        )

    @app.get("/icons/{name}", include_in_schema=False)
    def icon(name: str):
        path = STATIC_DIR / "icons" / name
        if "/" in name or "\\" in name or name.startswith(".") or not path.is_file():
            raise HTTPException(404)
        return FileResponse(path, headers={"Cache-Control": "public, max-age=86400"})

    # --- browser notifications ------------------------------------------------

    @app.get("/push/key", summary="VAPID public key for PushManager.subscribe()")
    def push_key():
        return {"public_key": c().push.public_key}

    @app.post("/push/subscribe", status_code=201, summary="Get a browser notification for every new listing")
    def push_subscribe(body: PushSubscriptionIn):
        try:
            validate_subscription(body.endpoint, body.keys.p256dh, body.keys.auth)
        except SubscriptionError as exc:
            raise HTTPException(400, str(exc))
        db = c().db
        lang, filters = body.lang, body.filters
        if body.replaces and body.replaces != body.endpoint:
            old = db.get_push_subscription(body.replaces)
            if old is not None:
                lang = lang or old["lang"]
                filters = filters or old["filters"]
                db.delete_push_subscription(body.replaces)
        if not db.save_push_subscription(
            body.endpoint, body.keys.p256dh, body.keys.auth, lang, MAX_SUBSCRIPTIONS, filters
        ):
            raise HTTPException(503, "Too many subscriptions")
        return {"ok": True}

    @app.post("/push/unsubscribe", summary="Stop browser notifications")
    def push_unsubscribe(body: PushUnsubscribe):
        return {"removed": c().db.delete_push_subscription(body.endpoint)}

    @app.get("/health")
    def health():
        return {"ok": True}

    @app.get("/meta", summary="Districts, sources, inquiry statuses and email setup, for the UI")
    def meta():
        return {
            "districts": DISTRICTS,
            "sources": [s.name for s in c().service.sources if not s.name.startswith("_")],
            "transitions": {k: sorted(v) for k, v in TRANSITIONS.items()},
            "email_configured": c().mailer.configured,
            "public_mode": c().settings.public_mode,
            "last_updated": {op: c().db.last_updated(op) for op in ("rent", "sale")},
        }

    @app.get("/sources")
    def sources():
        return [s.name for s in c().service.sources if not s.name.startswith("_")]

    # --- listings -----------------------------------------------------------

    @app.post("/refresh", dependencies=PRIVATE, summary="Fetch fresh listings from all sources for a query")
    async def refresh(query: SearchQuery):
        result = await c().service.refresh(query)
        return {"sources": {k: asdict(v) for k, v in result.sources.items()}, "new": len(result.new_listing_ids)}

    @app.post("/search", response_model=list[StoredListing], summary="Search stored listings (deduplicated)")
    async def search(query: SearchQuery, refresh: bool = Query(False, description="Refresh sources first")):
        if refresh and not c().settings.public_mode:
            await c().service.refresh(query)
        return c().service.search(query)

    @app.get("/listings/{listing_id}", response_model=StoredListing)
    def get_listing(listing_id: int):
        listing = c().db.get_listing(listing_id)
        if listing is None or (c().settings.public_mode and listing.source in c().disabled_sources):
            raise HTTPException(404, "listing not found")
        return listing

    # --- saved searches / alerts --------------------------------------------

    @app.post("/searches", dependencies=PRIVATE, response_model=SavedSearch, status_code=201)
    def create_search(body: SavedSearchIn):
        return c().db.create_search(body)

    @app.get("/searches", dependencies=PRIVATE, response_model=list[SavedSearch])
    def list_searches():
        return c().db.list_searches()

    @app.delete("/searches/{search_id}", dependencies=PRIVATE, status_code=204)
    def delete_search(search_id: int):
        if not c().db.delete_search(search_id):
            raise HTTPException(404, "search not found")
        return Response(status_code=204)

    @app.post("/searches/{search_id}/run", dependencies=PRIVATE, response_model=list[StoredListing], summary="Run now; returns new matches")
    async def run_search(search_id: int, refresh: bool = True):
        search = c().db.get_search(search_id)
        if search is None:
            raise HTTPException(404, "search not found")
        return await c().service.run_saved_search(search, refresh=refresh)

    # --- applicant profile ----------------------------------------------------

    @app.get("/profile", dependencies=PRIVATE, response_model=ApplicantProfile)
    def get_profile():
        return c().db.get_profile()

    @app.put("/profile", dependencies=PRIVATE, response_model=ApplicantProfile)
    def put_profile(profile: ApplicantProfile):
        return c().db.save_profile(profile)

    # --- inquiries / visits ---------------------------------------------------

    @app.post("/inquiries", dependencies=PRIVATE, response_model=Inquiry, status_code=201, summary="Draft a message to the agency")
    def create_inquiry(body: InquiryIn):
        return booking_call(c().booking.create, body)

    @app.get("/inquiries", dependencies=PRIVATE, response_model=list[Inquiry])
    def list_inquiries(status: InquiryStatus | None = None):
        return c().db.list_inquiries(status)

    @app.get("/inquiries/{inquiry_id}", dependencies=PRIVATE, response_model=Inquiry)
    def get_inquiry(inquiry_id: int):
        inquiry = c().db.get_inquiry(inquiry_id)
        if inquiry is None:
            raise HTTPException(404, "inquiry not found")
        return inquiry

    @app.post("/inquiries/{inquiry_id}/send", dependencies=PRIVATE, response_model=Inquiry, summary="Send a draft (email or manual)")
    async def send_inquiry(inquiry_id: int):
        try:
            return await c().booking.send(inquiry_id)
        except BookingError as exc:
            raise HTTPException(409, str(exc))

    @app.patch("/inquiries/{inquiry_id}", dependencies=PRIVATE, response_model=Inquiry, summary="Edit draft / record replies & visits")
    def update_inquiry(inquiry_id: int, body: InquiryUpdate):
        return booking_call(c().booking.update, inquiry_id, body)

    @app.get("/inquiries/{inquiry_id}/visit.ics", dependencies=PRIVATE, summary="Calendar file for the scheduled visit")
    def visit_ics(inquiry_id: int):
        ics = booking_call(c().booking.visit_ics, inquiry_id)
        return Response(
            ics,
            media_type="text/calendar",
            headers={"Content-Disposition": f'attachment; filename="visit-{inquiry_id}.ics"'},
        )

    return app


app = create_app()
