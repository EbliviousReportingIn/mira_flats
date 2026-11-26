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

`agencies.example.json` comes with two Barcelona agencies, tested against their live sites in
November 2026:

| Agency | Rent | Sale | Notes |
|---|---|---|---|
| [ShBarcelona](https://www.shbarcelona.com) | long-term flats (≈10) | flats (≈50) | Commercial premises filtered out. Lift only marked when listed. |
| [Tecnocasa](https://www.tecnocasa.es) | homes (few) | homes (≈200, 15 pages) | Location is district-level. A sale refresh takes about a minute at 3 s per page. |

Neither publishes an email address for listings, so visit requests go through the listing's
contact form (*Send manually* in the UI).

Agencies I checked and left out, so you don't have to:
- **Lucas Fox**: Cloudflare bot challenge.
- **Engel & Völkers**, **Servihabitat**: `robots.txt` disallows their search pages.
- **donpiso**, **RE/MAX**, **Solvia**, **Monapart**, **Comprarcasa**: listings load with
  JavaScript after the page, so the HTML has none to read.
- **barcelona-home.com**: the site is down.
- **Housfy**, **Century 21**: not checked yet.

Sites change their markup, so if a source starts returning 0 listings, check its config.

**Adding an agency:** open its Barcelona results page and view the source.
- `<script type="application/ld+json">` with `Apartment`, `Offer` or `RealEstateListing`
  entries: `search_urls` (plus `fetch_details` if the cards lack price or size) is enough.
- Listings embedded as JSON (`<script id="__NEXT_DATA__">`, or a component attribute like
  `:estate="{…}"`): use `embedded_json`, as in both shipped configs. `selector` finds the
  element, `attribute` reads JSON from an attribute, `items_path` points at the list, and
  `fields` maps listing fields (`id`, `url`, `title`, `address`, `price`, `size_m2`,
  `bedrooms`, `bathrooms`, `neighborhood`, `district`, `elevator`, `furnished`,
  `description`, `image`) to paths such as `zone.description`, `images.0.url` or
  `features[name=bedrooms].value`. Use `link_pattern` when the JSON has no URL, and `include`
  to keep only certain property types.
- Neither: fill in `selectors` with CSS selectors for a listing card and its price, address
  and features.

Each `search_urls` entry is a URL or `{"url": …, "operation": "rent" | "sale"}`. URLs can use
`{page}`, `{min_price}`, `{max_price}`, `{min_bedrooms}` and `{min_size}`. Pagination stops at
an empty page, a 404, or a page that repeats the previous one.

## Web UI

Run `mira-flats serve` and open http://127.0.0.1:8000. The UI is a single HTML file
(`mira_flats/static/index.html`) with no build step, served by the API.

- **Search**: filter by rent or buy, price (with quick presets), minimum bedrooms, size,
  districts and barris, furnished, lift and source. You can also show only flats below the
  district €/m², flats whose price has dropped, or flats first seen in the last 48 hours.
  Filters are kept in the URL, so you can bookmark or share a search. *Fetch new listings*
  pulls fresh results from every source.
- **Listing panel**: photos, key numbers, price history, every site the flat is listed on, and
  contact details, plus *Request a visit*: choose a language and the times you can visit,
  review the draft, then send it.
- **Saved searches**: save the current filters with email, Telegram or webhook alerts, and run
  any of them on demand.
- **Inquiries**: follow each flat from draft to sent, visit scheduled, applied and decision.
  Copy messages for portals that have no email address, add notes, and download each visit as
  a calendar file.
- **Profile**: the applicant details that go into every message.

Light and dark themes, and phone layouts, are supported.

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

## Tests

```bash
pytest
```

All tests run offline: the HTTP calls are mocked, including the Idealista API, robots.txt and
429 back-off.
