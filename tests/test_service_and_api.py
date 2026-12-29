import asyncio
import json
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mira_flats.app import Container, create_app
from mira_flats.config import Settings
from mira_flats.models import Listing, SearchQuery
from mira_flats.sources.agency import load_agency_configs


class FakeSource:
    def __init__(self, name, listings):
        self.name = name
        self.listings = listings
        self.calls = 0

    async def fetch(self, query):
        self.calls += 1
        return list(self.listings)

    async def aclose(self):
        pass


class BrokenSource(FakeSource):
    async def fetch(self, query):
        raise RuntimeError("site down")


def L(source, sid, **kw):
    base = dict(source=source, source_id=sid, url=f"https://{source}.test/{sid}", title=f"{source} {sid}")
    base.update(kw)
    return Listing(**base)


GRACIA_FLAT = dict(lat=41.4046, lon=2.1572, size_m2=70, bedrooms=2, neighborhood="Vila de Gràcia")


@pytest.fixture
def container(tmp_path):
    settings = Settings(db_path=str(tmp_path / "t.db"), agencies_file=None, email_dry_run=True)
    sources = [
        FakeSource("idealista", [
            L("idealista", "1", price=1450, district="Gràcia", **GRACIA_FLAT),
            L("idealista", "2", price=1100, size_m2=55, bedrooms=1, neighborhood="El Raval", district="Ciutat Vella"),
            L("idealista", "3", price=2500, size_m2=120, bedrooms=3, neighborhood="Sant Gervasi-Galvany"),
        ]),
        # same Gràcia flat, slightly cheaper, coords differ in the 5th decimal, size rounds to the same bucket
        FakeSource("agency", [
            L("agency", "a", price=1400, contact_email="hola@agency.test",
              **{**GRACIA_FLAT, "lat": 41.40462, "size_m2": 71}),
        ]),
        BrokenSource("broken", []),
    ]
    c = Container(settings, sources=sources)
    yield c


def test_refresh_dedupe_and_price_history(container):
    svc = container.service
    result = asyncio.run(svc.refresh(SearchQuery()))
    assert result.sources["idealista"].new == 3
    assert result.sources["broken"].error.startswith("RuntimeError")

    hits = svc.search(SearchQuery(max_price=1500, min_bedrooms=2, areas=["Gràcia"]))
    assert len(hits) == 1
    assert hits[0].source == "agency" and hits[0].price == 1400  # cheapest copy is primary
    assert [o.source for o in hits[0].also_listed_on] == ["idealista"]

    # price drop is tracked
    svc.sources[0].listings[0] = L("idealista", "1", price=1350, district="Gràcia", **GRACIA_FLAT)
    result = asyncio.run(svc.refresh(SearchQuery()))
    assert result.sources["idealista"].price_changed == 1 and result.sources["idealista"].new == 0
    l = container.db.get_listing(1)
    assert [p.price for p in l.price_history] == [1450, 1350]

    assert [h.price for h in svc.search(SearchQuery(sort="price_asc"))] == [1100, 1350, 2500]


def test_saved_search_alerts_only_once(container):
    from mira_flats.models import NotifyChannels, SavedSearchIn

    search = container.db.create_search(
        SavedSearchIn(name="gracia", query=SearchQuery(areas=["gracia"]), notify=NotifyChannels(email="me@x.test"))
    )
    fresh = asyncio.run(container.service.run_saved_search(search))
    assert len(fresh) == 1
    assert len(container.mailer.outbox) == 1 and "gracia" in container.mailer.outbox[0].subject
    assert asyncio.run(container.service.run_saved_search(search)) == []
    assert len(container.mailer.outbox) == 1


def test_api_booking_flow(container):
    with TestClient(create_app(container)) as client:
        assert set(client.get("/sources").json()) == {"idealista", "agency", "broken"}
        results = client.post("/search?refresh=true", json={"areas": ["Gràcia"]}).json()
        flat = results[0]
        assert flat["source"] == "agency"

        # sending requires a profile
        draft = client.post("/inquiries", json={"listing_id": flat["id"], "language": "es", "visit_slots": [
            {"start": "2026-12-03T18:00:00", "end": "2026-12-03T20:00:00"}]}).json()
        assert draft["status"] == "draft" and draft["recipient"] == "hola@agency.test"
        assert "jueves 03/12 18:00–20:00" in draft["message"]
        assert client.post(f"/inquiries/{draft['id']}/send").status_code == 409

        client.put("/profile", json={
            "full_name": "Alex Doe", "email": "alex@example.com", "phone": "+34 600 000 000",
            "occupation": "Software engineer", "monthly_net_income": 4000, "has_nie": True,
            "documents_ready": ["NIE", "contrato"],
        })
        # regenerate draft with profile filled in
        draft = client.post("/inquiries", json={"listing_id": flat["id"], "language": "en"}).json()
        assert "Net income: 4.000 €/month" in draft["message"] and "Alex Doe" in draft["message"]

        sent = client.post(f"/inquiries/{draft['id']}/send").json()
        assert sent["status"] == "sent"
        assert container.mailer.outbox[-1].to == "hola@agency.test"
        assert container.mailer.outbox[-1].reply_to == "alex@example.com"

        # invalid transition
        assert client.patch(f"/inquiries/{draft['id']}", json={"status": "accepted"}).status_code == 409
        # schedule the visit -> calendar file
        upd = client.patch(f"/inquiries/{draft['id']}", json={"visit_at": "2026-12-03T18:30:00", "note": "call from Marta"})
        assert upd.json()["status"] == "visit_scheduled"
        ics = client.get(f"/inquiries/{draft['id']}/visit.ics")
        assert ics.headers["content-type"].startswith("text/calendar")
        assert "DTSTART:20261203T173000Z" in ics.text  # 18:30 Madrid (CET) = 17:30 UTC

        # an idealista-only listing has no email -> manual
        raval = client.post("/search", json={"areas": ["Raval"]}).json()[0]
        d = client.post("/inquiries", json={"listing_id": raval["id"]}).json()
        manual = client.post(f"/inquiries/{d['id']}/send").json()
        assert manual["status"] == "manual_pending"
        assert manual["contact_url"] == raval["url"]


def test_ui_and_meta(container):
    with TestClient(create_app(container)) as client:
        page = client.get("/")
        assert page.status_code == 200 and "<title>Mira Flats</title>" in page.text
        meta = client.get("/meta").json()
        assert "Gràcia" in meta["districts"] and "La Vila de Gràcia" in meta["districts"]["Gràcia"]
        assert meta["transitions"]["draft"] == ["cancelled", "manual_pending", "sent"]
        assert meta["email_configured"] is True  # dry-run counts as configured


def test_publication_date_kept_and_used_for_newest(container):
    from datetime import timezone

    db, svc = container.db, container.service
    old = datetime(2026, 11, 1, tzinfo=timezone.utc)
    db.upsert_listing(L("agency", "p1", price=1000, published_at=old))
    db.upsert_listing(L("agency", "p1", price=1000))  # a later run where the page omitted the date
    assert db.get_listing(1).published_at == old
    db.upsert_listing(L("agency", "p1", price=1000, published_at=datetime(2026, 11, 3, tzinfo=timezone.utc)))
    assert db.get_listing(1).published_at == old  # earliest date wins
    db.upsert_listing(L("agency", "p2", price=1100))  # no date: falls back to first_seen (now)
    assert [l.source_id for l in svc.search(SearchQuery(sort="newest"))] == ["p2", "p1"]


def test_public_mode_hides_personal_features(tmp_path):
    settings = Settings(db_path=str(tmp_path / "p.db"), agencies_file=None, email_dry_run=True, public_mode=True)
    c = Container(settings, sources=[FakeSource("agency", [L("agency", "1", price=1200, size_m2=60, bedrooms=2,
                                                            neighborhood="Sant Antoni", contact_phone="+34 900")])])
    asyncio.run(c.service.refresh(SearchQuery()))  # what the scheduled refresh does
    with TestClient(create_app(c)) as client:
        assert client.get("/").status_code == 200
        meta = client.get("/meta").json()
        assert meta["public_mode"] is True and meta["last_updated"]["rent"]
        hits = client.post("/search", json={"areas": ["Eixample"]}).json()
        assert hits[0]["contact_phone"] == "+34 900"
        for method, path in [("get", "/profile"), ("put", "/profile"), ("get", "/inquiries"), ("post", "/inquiries"),
                             ("get", "/searches"), ("post", "/searches"), ("post", "/refresh")]:
            assert client.request(method.upper(), path, json={}).status_code == 404, path
        # ?refresh=true is ignored rather than letting visitors trigger fetching
        client.post("/search?refresh=true", json={})
        assert c.service.sources[0].calls == 1


def test_lease_term_filter(container):
    for sid, term in (("s", "short"), ("l", "long"), ("u", None)):
        container.db.upsert_listing(L("agency", sid, price=1000, lease_term=term))
    container.db.upsert_listing(L("agency", "sale", price=300000, operation="sale"))
    with TestClient(create_app(container)) as client:
        def found(**query):
            return {l["source_id"] for l in client.post("/search", json=query).json()}

        assert found() == {"s", "l", "u"}
        assert found(lease_term="short") == {"s"}
        assert found(lease_term="long") == {"l", "u"}  # no stated length counts as an ordinary lease
        assert found(operation="sale", lease_term="short") == {"sale"}  # rentals only
        assert client.post("/search", json={"lease_term": "weekly"}).status_code == 422


def test_disabled_agency_is_not_fetched_and_its_stored_listings_are_hidden(tmp_path):
    path = tmp_path / "agencies.json"

    def start(enabled):
        path.write_text(json.dumps({"agencies": [
            {"name": "Off", "enabled": enabled, "search_urls": ["https://off.test/"]},
            {"name": "On", "search_urls": ["https://on.test/"]},
        ]}))
        return Container(Settings(db_path=str(tmp_path / "d.db"), agencies_file=str(path), public_mode=True, refresh_hours=0))

    c = start(True)
    off_id, _ = c.db.upsert_listing(L("Off", "1", price=1000))
    on_id, _ = c.db.upsert_listing(L("On", "1", price=2000))
    assert len(c.service.search(SearchQuery())) == 2
    asyncio.run(c.aclose())

    with TestClient(create_app(start(False))) as api:
        assert api.get("/sources").json() == ["On"]
        assert [l["source"] for l in api.post("/search", json={}).json()] == ["On"]
        assert api.get(f"/listings/{off_id}").status_code == 404
        assert api.get(f"/listings/{on_id}").status_code == 200

    # Switching it back on and fetching the listing again restores it.
    c = start(True)
    c.db.upsert_listing(L("Off", "1", price=1000))
    assert len(c.service.search(SearchQuery())) == 2
    asyncio.run(c.aclose())


def test_shipped_agencies_are_all_disabled():
    configs = load_agency_configs(str(Path(__file__).parent.parent / "agencies.example.json"))
    assert len(configs) == 12 and not any(a.enabled for a in configs)
