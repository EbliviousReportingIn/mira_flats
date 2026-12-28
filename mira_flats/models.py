from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field

Operation = Literal["rent", "sale"]
LeaseTerm = Literal["short", "long"]  # short: 1-11 months (seasonal / "temporal"); long: 12 months or more
SortOrder = Literal["newest", "price_asc", "price_desc", "eur_per_m2", "deal"]


class SearchQuery(BaseModel):
    operation: Operation = "rent"
    min_price: float | None = None
    max_price: float | None = None
    min_size: float | None = Field(None, description="m²")
    max_size: float | None = Field(None, description="m²")
    min_bedrooms: int | None = None
    max_bedrooms: int | None = None
    areas: list[str] = Field(
        default_factory=list,
        description="Districts or barris, e.g. ['Gràcia', 'Sant Antoni', 'Poblenou']. Empty = whole city.",
    )
    furnished: bool | None = None
    elevator: bool | None = None
    lease_term: LeaseTerm | None = Field(
        None,
        description="Rentals only. 'short' = 1-11 months: listings that say so. 'long' = 12+ months: every "
        "rental not marked short-term, since ads for ordinary leases rarely state a length.",
    )
    sources: list[str] | None = Field(None, description="Restrict to these source names")
    sort: SortOrder = "newest"
    limit: int = Field(100, ge=1, le=1000)


class Listing(BaseModel):
    """A listing as normalised from any source."""

    source: str
    source_id: str
    url: str
    title: str = ""
    operation: Operation = "rent"
    price: float | None = None
    size_m2: float | None = None
    bedrooms: int | None = None
    bathrooms: int | None = None
    floor: str | None = None
    address: str | None = None
    neighborhood: str | None = None
    district: str | None = None
    municipality: str | None = None
    lat: float | None = None
    lon: float | None = None
    furnished: bool | None = None
    elevator: bool | None = None
    lease_term: LeaseTerm | None = Field(None, description="Rentals only; null when the source doesn't say")
    description: str | None = None
    images: list[str] = Field(default_factory=list)
    agency_name: str | None = None
    contact_phone: str | None = None
    contact_email: str | None = None
    published_at: datetime | None = Field(
        None, description="When the advertiser published the listing, if the source says so"
    )


class PricePoint(BaseModel):
    price: float
    seen_at: datetime


class OtherListing(BaseModel):
    id: int
    source: str
    url: str
    price: float | None


class StoredListing(Listing):
    id: int
    fingerprint: str
    first_seen: datetime
    last_seen: datetime
    active: bool = True
    price_history: list[PricePoint] = Field(default_factory=list)
    eur_per_m2: float | None = None
    district_median_eur_per_m2: float | None = None
    also_listed_on: list[OtherListing] = Field(default_factory=list)


# --- alerts -----------------------------------------------------------------


class NotifyChannels(BaseModel):
    email: str | None = None
    webhook_url: str | None = Field(None, description="Receives a JSON POST (Slack/Discord/ntfy/n8n...)")
    telegram_chat_id: str | None = None


class SavedSearchIn(BaseModel):
    name: str
    query: SearchQuery
    notify: NotifyChannels = Field(default_factory=NotifyChannels)


class SavedSearch(SavedSearchIn):
    id: int
    active: bool = True
    created_at: datetime
    last_run_at: datetime | None = None


# --- booking ----------------------------------------------------------------

InquiryStatus = Literal[
    "draft",
    "manual_pending",  # no email channel: user has to paste the message into the portal's form
    "sent",
    "replied",
    "visit_scheduled",
    "visited",
    "applied",
    "accepted",
    "rejected",
    "cancelled",
]
Language = Literal["es", "en", "ca"]


class ApplicantProfile(BaseModel):
    """What Barcelona landlords/agencies ask for up front. Sending it in the first
    message noticeably improves reply rates."""

    full_name: str = ""
    email: str = ""
    phone: str = ""
    occupation: str | None = Field(None, examples=["Software engineer, permanent contract (indefinido)"])
    monthly_net_income: int | None = None
    occupants: int = 1
    pets: str | None = None
    move_in_date: date | None = None
    lease_months: int | None = 12
    has_nie: bool | None = None
    documents_ready: list[str] = Field(
        default_factory=list, examples=[["NIE", "employment contract", "last 3 payslips"]]
    )
    extra: str | None = None


class VisitSlot(BaseModel):
    start: datetime
    end: datetime | None = None


class InquiryIn(BaseModel):
    listing_id: int
    language: Language = "es"
    visit_slots: list[VisitSlot] = Field(default_factory=list)
    recipient: str | None = Field(None, description="Override the agency email")
    custom_note: str | None = None


class InquiryEvent(BaseModel):
    at: datetime
    status: InquiryStatus
    note: str | None = None


class Inquiry(BaseModel):
    id: int
    listing_id: int
    status: InquiryStatus
    language: Language
    subject: str
    message: str
    recipient: str | None
    contact_url: str
    visit_slots: list[VisitSlot] = Field(default_factory=list)
    visit_at: datetime | None = None
    notes: str | None = None
    events: list[InquiryEvent] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class InquiryUpdate(BaseModel):
    status: InquiryStatus | None = None
    visit_at: datetime | None = None
    note: str | None = None
    message: str | None = Field(None, description="Edit the draft before sending")
    recipient: str | None = None


class PushKeys(BaseModel):
    p256dh: str = Field(max_length=200)
    auth: str = Field(max_length=100)


class PushFilters(BaseModel):
    """Which new flats a device is notified about. Empty fields mean "any"."""

    operations: list[Operation] = Field(default_factory=lambda: ["rent", "sale"], min_length=1, max_length=2)
    max_price_rent: float | None = Field(None, ge=0, description="€/month")
    max_price_sale: float | None = Field(None, ge=0, description="€")
    min_bedrooms: int | None = Field(None, ge=0, le=10)
    areas: list[str] = Field(default_factory=list, max_length=80, description="Districts or barris; empty = whole city")

    def query(self, operation: str) -> SearchQuery:
        return SearchQuery(
            operation=operation,
            max_price=self.max_price_rent if operation == "rent" else self.max_price_sale,
            min_bedrooms=self.min_bedrooms,
            areas=self.areas,
        )


class PushSubscriptionIn(BaseModel):
    """A browser's PushSubscription (as from `subscription.toJSON()`), plus the UI language."""

    endpoint: str = Field(max_length=1000)
    keys: PushKeys
    lang: Literal["en", "es"] | None = None
    replaces: str | None = Field(None, max_length=1000, description="Endpoint of a subscription this one renews")
    filters: PushFilters | None = Field(None, description="What to be notified about; omit to keep the current filters")


class PushUnsubscribe(BaseModel):
    endpoint: str = Field(max_length=1000)
