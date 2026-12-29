# Mira Flats

A self-hosted service that collects apartment listings in Barcelona from **Idealista** and
**real-estate agency websites** into one de-duplicated feed. It alerts you when new matches
appear and handles the "booking" part: it drafts and sends visit requests, tracks replies and
viewings, and produces calendar files for each visit.

## How it works

```
 Idealista API ─┐                    ┌─ /search   deduplicated, ranked results
 Agency sites ──┼─► normalise ─► SQLite ─┼─ alerts    email / webhook / Telegram on new matches
 (JSON-LD/CSS)  ┘   + fingerprint        └─ booking   draft → send → visit → apply → decision
```

- **Idealista** uses the [official API](https://developers.idealista.com) only. The website's
  terms forbid scraping and it is protected against bots. You need to request API keys, and the
  default quota is small (roughly 100 requests a month), so keep `IDEALISTA_MAX_PAGES=1` and
  poll sparingly.
- **Agency websites** are set up in `agencies.json`. The adapter reads schema.org JSON-LD
  (which many agency CMSs include), the JSON a site embeds for its own front end, or CSS
  selectors for the listing cards, and can optionally open each detail page to fill in missing
  fields. It honours `robots.txt` (including
  `Crawl-delay`), waits 3 s between requests to the same host by default, backs off on
  429/503, and does not try to get past CAPTCHAs or bot walls. Add only sites whose terms
  allow automated access. Fotocasa and Habitaclia, like Idealista, don't.
- **De-duplication**: the same flat listed by three agencies appears once, with
  `also_listed_on` pointing to the other copies. The fingerprint combines location (a grid of
  about 100 m, or the street and number), a 5 m² size bucket and the number of bedrooms.
  Price is left out on purpose. Matching is heuristic: Idealista sometimes hides the exact
  location, so a few duplicates can slip through.
- **Price tracking**: every price change is recorded in `price_history`. Each result also
  shows its `eur_per_m2` and the median €/m² for its district, so `sort=deal` surfaces
  under-priced flats.
- **Areas** accept districts or barris in Catalan, Spanish or English, with or without
  accents: `Gràcia`, `gracia`, `Poblenou`, `El Born`, `Sant Antoni`, `Eixample`…

## Booking: what it can and can't do

You can't book a long-term rental in Barcelona instantly, and Idealista has no API for contacting
advertisers. So "booking" is a pipeline, and **nothing is sent until you call `/send`**:

1. `PUT /profile`: your name, contact details, job, income, move-in date, NIE, and the documents
   you have ready. Agencies screen on these, so including them in the first message gets
   noticeably more replies.
2. `POST /inquiries`: drafts a message in Spanish, Catalan or English, including the viewing
   slots you're available for. Use `PATCH` to edit it before sending.
3. `POST /inquiries/{id}/send`:
   - if the agency has an email address, it's sent from your SMTP account with `Reply-To` set
     to you → status `sent`;
   - otherwise (all Idealista listings) → `manual_pending`, with the message ready to paste
     into the contact form at `contact_url`.
4. `PATCH /inquiries/{id}` records how it goes: `replied` → `visit_scheduled` (set
   `visit_at`) → `visited` → `applied` → `accepted`/`rejected`. Invalid jumps are rejected.
5. `GET /inquiries/{id}/visit.ics` gives you the viewing as a calendar file.

## Setup

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
cp .env.example .env                    # add Idealista keys, SMTP settings
cp agencies.example.json agencies.json  # ready-made Barcelona agencies (see below)
```

### Agencies

**All twelve are currently switched off** (`"enabled": false`), because none of their terms gives
permission to republish listings. Get an agency's permission before setting it to `true`, then
restart. Listings already stored from a disabled agency are hidden at startup, not deleted.

`agencies.example.json` comes with twelve Barcelona agencies, each tested against its live site
in late November 2026. Counts are what the site listed for Barcelona city at the time.

| Agency | Rent | Sale | Notes |
|---|---|---|---|
| [aProperties](https://www.aproperties.es) | ≈50 | ≈430 | Sale refresh ≈1 min (20 pages). |
| [aTemporal](https://www.atemporalbarcelona.es) | ≈160 | – | Monthly rentals (32 days–11 months). |
| [Bcn Advisors](https://www.bcn-advisors.com) | ≈7 | ≈280 | Mostly high-end. |
| [Coldwell Banker](https://www.coldwellbanker.es) | ≈10 | ≈290 | Nearby-town suggestions filtered out. |
| [Housfy](https://housfy.com) | ≈1 | ≈90 | "Recently rented/sold" listings skipped. |
| [iad](https://www.iadespana.es) | ≈3 | ≈100 | Cards show no neighbourhood, so area filters skip these. |
| [Larsson Estate](https://www.larssonestate.com) | – | ≈8 | First results page only (pagination is per-session). |
| [Loca Barcelona](https://www.locabarcelona.com) | ≈4 | – | Long-term rentals. |
| [Max Ricart](https://www.maxricart.com) | ≈15 | ≈110 | Luxury; area taken from the listing title. |
| [Serviguest](https://serviguest.com) | ≈30 | – | Monthly rentals; a few are in nearby towns. |
| [ShBarcelona](https://www.shbarcelona.com) | ≈10 | ≈50 | Commercial premises filtered out. |
| [Tecnocasa](https://www.tecnocasa.es) | ≈2 | ≈210 | Sale refresh ≈1 min (15 pages). |

None of them publishes an email address per listing, so visit requests go through each
listing's contact form (*Send manually* in the UI). Fetching every source for sale takes a few
minutes, because each site gets at most one request every 3–5 seconds.

Agencies I checked and left out, so you don't have to:
- **Bot protection**: Lucas Fox (Cloudflare challenge), Sotheby's International Realty.
- **`robots.txt` disallows the search pages**: Engel & Völkers, Servihabitat, BARNES.
- **Listings load with JavaScript, so the HTML has none**: donpiso, RE/MAX, Solvia, Monapart,
  Comprarcasa, Century 21, Apartment Barcelona, Globexs, Equinox, Atbarcelona, My Space
  Barcelona, Redpiso, Selekta Properties.
- **No Barcelona homes listed**: GuinotPrunera (2 of 377 for sale), Gilmar, Espígul, Testa Homes.
- **Site down or redirects elsewhere**: barcelona-home.com, Look & Find, Casamona, Oi Realtor.
- **Platforms rather than agencies** (not added): Idealista, Fotocasa, Habitaclia, Spotahome,
  HousingAnywhere, Blueground, Flatio.

Sites change their markup, so if a source starts returning 0 listings, check its config.

**Adding an agency:** open its Barcelona results page and view the source.
- `<script type="application/ld+json">` with `Apartment`, `Offer` or `RealEstateListing`
  entries: `search_urls` (plus `fetch_details` if the cards lack price or size) is enough.
- Listings embedded as JSON (`<script id="__NEXT_DATA__">`, or a component attribute like
  `:estate="{…}"`): use `embedded_json`, as in both shipped configs. `selector` finds the
  element, `attribute` reads JSON from an attribute, `items_path` points at the list, and
  `fields` maps listing fields (`id`, `url`, `title`, `address`, `price`, `size_m2`,
  `bedrooms`, `bathrooms`, `neighborhood`, `district`, `elevator`, `furnished`,
  `description`, `image`, `published_at`) to paths such as `zone.description`, `images.0.url` or
  `features[name=bedrooms].value`. Use `link_pattern` when the JSON has no URL, and `include`
  to keep only certain property types.
- Neither: fill in `selectors` with CSS selectors for a listing card (`card`, `link`) and its
  `title`, `price`, `size`, `bedrooms`, `bathrooms`, `neighborhood`, `address`, `features`,
  `image` and `published`. Unset ones fall back sensibly: the card's first heading becomes the title, the first
  euro amount the price, and the whole card text is parsed for m², rooms and lift.
- `require_text` (per agency or per search URL) keeps only listings whose field contains some
  text, e.g. `{"neighborhood": "Barcelona"}` or `{"url": "/alquiler/"}`.

**Publication date.** Cards show when a listing was published, which says far more about how
fresh it is than when Mira Flats first saw it. It comes from JSON-LD `datePosted` /
`datePublished`, an `article:published_time` meta tag on detail pages, or the `published_at`
field / `published` selector above; ISO dates, Unix timestamps, `12/11/2026`,
`3 de noviembre` and relative text such as `hace 3 días` or `fa 2 setmanes` are understood.
Where a source gives no date, the card says "seen …" instead, so the two are never confused.

**Rental length.** Rentals are marked short-term (1–11 months) or long-term (12+) from what the ad
says ("alquiler temporal", "larga estancia", "contract duration is 5 years"…), or else from the
agency's `lease_term` (`"short"` or `"long"`) in its config; set it for agencies that only do one
kind. If neither says, the length is shown as "Not stated". The 12+ filter includes those
flats, because ordinary leases rarely mention a length; the 1–11 filter leaves them out.

Each `search_urls` entry is a URL or `{"url": …, "operation": "rent" | "sale"}`. URLs can use
`{page}`, `{min_price}`, `{max_price}`, `{min_bedrooms}` and `{min_size}`. Pagination stops at
an empty page, a 404, or a page that repeats the previous one.

## Web UI

Run `mira-flats serve` and open http://127.0.0.1:8000. The UI is a single HTML file
(`mira_flats/static/index.html`) with no build step, served by the API.

- **Search**: filter by rent or buy, rental length (1–11 months or 12+), price (with quick presets), minimum bedrooms, size,
  districts and barris, furnished, lift and source. You can also show only flats below the
  district €/m², flats whose price has dropped, or flats first seen in the last 48 hours.
  Filters are kept in the URL, so you can bookmark or share a search. *Fetch new listings*
  pulls fresh results from every source.
- **Listing panel**: photos, key numbers, price history, every site the flat is listed on, and
  contact details, plus *Request a visit*: choose a language and the times you can visit,
  review the draft, then send it.
- **Favourites and contacted**: the heart on a card (or in the listing panel) adds a flat to
  your favourites, and the tick marks it as contacted, with the date. Both lists live in the
  **Shortlist** tab, and the filters can show favourites only or hide flats you've contacted.
  They're stored in your browser (localStorage), not on the server, so they work in public mode
  too but don't follow you to another browser or device. A flat that has since disappeared stays
  on the list, marked "No longer listed".
- **Saved searches**: save the current filters with email, Telegram or webhook alerts, and run
  any of them on demand.
- **Inquiries**: follow each flat from draft to sent, visit scheduled, applied and decision.
  Copy messages for portals that have no email address, add notes, and download each visit as
  a calendar file.
- **Profile**: the applicant details that go into every message.

- **Install as an app + new-listing notifications**: a banner invites visitors to install Mira
  Flats on their phone's home screen, with step-by-step instructions for iPhone/iPad (Safari →
  Share → *Add to Home Screen*) and Android (Chrome → ⋮ → *Install app*), so they get a
  notification every time a new listing is published. On Android and desktop browsers
  notifications also work without installing; on iPhone and iPad they need the home-screen app
  (iOS 16.4 or later). Closing the banner hides it for 30 days; the bell in the header brings it
  back and turns notifications off again.

Light and dark themes, and phone layouts, are supported.

### Browser notifications

Mira Flats is a Progressive Web App (`/manifest.webmanifest`, service worker `/sw.js`) and sends
standard Web Push notifications, with no third-party service to sign up for:

- After each refresh (scheduled or *Fetch new listings*), flats that weren't on the site before
  are announced to every subscriber: one notification per operation, such as "New flat for
  rent · 1.450 €/mo · 2 bd · 70 m² · Gràcia" or "12 new flats for rent". Tapping it opens the
  flat, or the "new in 48h" view. A flat that's only new on a second agency doesn't count, and
  the very first fetch, which fills an empty site, sends nothing.
- Each device chooses what it hears about: after turning notifications on (or from the bell),
  pick flats for rent, for sale or both, a maximum price for each, a minimum number of
  bedrooms and districts. The filters are stored with the subscription and checked on the
  server, so nothing else is sent. Devices that subscribed earlier keep getting everything.
- Messages are in the visitor's UI language (English or Spanish).
- The signing (VAPID) key is generated on first start and stored in the database, so keep the
  database on a persistent volume, or pin it with `MIRA_FLATS_VAPID_PRIVATE_KEY`. Replacing it
  silently ends every subscription.
- Push services see `mailto:hello@gimaev.com` as the sender's contact; set
  `MIRA_FLATS_VAPID_SUBJECT` to use another address.
- Push needs HTTPS (localhost is fine for testing). Subscriptions are only accepted for the
  browsers' own push services (Google, Mozilla, Apple, Microsoft), and expired ones are
  dropped automatically.

## Usage

```bash
# one-off search from the terminal
mira-flats search --max-price 1600 --min-bedrooms 2 --area Gràcia --area "Sant Antoni" --elevator --sort deal

# API + interactive docs at http://127.0.0.1:8000/docs
mira-flats serve
```

```bash
# saved search with alerts
curl -X POST localhost:8000/searches -H 'content-type: application/json' -d '{
  "name": "2-bed Gràcia/Eixample",
  "query": {"max_price": 1600, "min_bedrooms": 2, "areas": ["Gràcia", "Eixample"]},
  "notify": {"email": "you@example.com", "telegram_chat_id": "123456"}
}'
```

Alerts run while the server is up if `MIRA_FLATS_POLL_MINUTES` is set, or from cron with
`mira-flats run-alerts`. You're notified about each flat only once per saved search.

### API

| Method | Path | |
|---|---|---|
| POST | `/refresh` | Fetch from all sources for a query |
| POST | `/search?refresh=` | Query stored listings (deduplicated, `sort`: newest, price_asc, price_desc, eur_per_m2, deal) |
| GET | `/listings/{id}` | One listing, with its price history |
| POST/GET/DELETE | `/searches` | Saved searches; `POST /searches/{id}/run` runs one now |
| GET/PUT | `/profile` | Applicant profile used in messages |
| POST/GET/PATCH | `/inquiries` | Draft, list and update inquiries |
| POST | `/inquiries/{id}/send` | Send by email, or switch to manual |
| GET | `/inquiries/{id}/visit.ics` | Calendar file for the viewing |
| GET | `/push/key` | Public key for browser push subscriptions |
| POST | `/push/subscribe`, `/push/unsubscribe` | Browser notifications about new listings |

## Putting it online (public mode)

Set `MIRA_FLATS_PUBLIC=true` to run Mira Flats as a read-only public site:

- Visitors can search, filter and open listings. Each listing links to the agency's own page
  and shows its phone or email when the site provides one. They can also install the site as
  an app and get a notification for every new listing.
- Visit requests, the profile, inquiries, saved searches and the *Fetch new listings* button
  are hidden, and their API endpoints return 404, so nobody can read personal data, send
  email or make the server hammer the agencies.
- The server refreshes every source (rent, then sale) every `MIRA_FLATS_REFRESH_HOURS` hours,
  6 by default. Rentals appear within a minute of the first start, sales after a few minutes.

The included `Dockerfile` runs in public mode with the agencies enabled in
`agencies.example.json` (currently none, so it shows no listings) and keeps its database in `/data`.

### Deploying on Railway (about 15 minutes, roughly $5 a month)

1. Sign up at [railway.com](https://railway.com) with your GitHub account.
2. **New Project → Deploy from GitHub repo**, and pick this repository. Railway finds the
   `Dockerfile` by itself.
3. In the service, **Settings → Volumes → Add volume** with mount path `/data`. Without it, the
   listings are lost every time the app redeploys.
4. **Settings → Networking → Generate Domain** to get a public address like
   `mira-flats-production.up.railway.app`. You can add your own domain there too.
5. Open the address. "Listings are being collected" turns into results within a minute or two.

Every `git push` to `main` redeploys automatically. Render and Fly.io work the same way: build
from the `Dockerfile`, mount a disk at `/data`, and expose the port they give you in `$PORT`.

Before you share it widely: listing photos and descriptions belong to the agencies, and some
sites may block requests from cloud servers. Linking out to their pages, as the public site
does, is the safer setup. Check each site's terms if many people will use it.

## Tests

```bash
pytest
```

All tests run offline: the HTTP calls are mocked, including the Idealista API, robots.txt and
429 back-off.
