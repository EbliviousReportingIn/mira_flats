"""Inquiry & visit pipeline.

Long-term rentals in Barcelona aren't "booked" instantly: you contact the agency,
schedule a visit, then apply with documents. This module drafts the first
message (with the applicant details agencies screen on), sends it by email when
the agency has an address, otherwise hands back the text + listing URL to paste
into the portal's contact form, and tracks the inquiry through to a decision.
Nothing is ever sent without an explicit /send call.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .db import Database, now
from .models import (
    ApplicantProfile,
    Inquiry,
    InquiryEvent,
    InquiryIn,
    InquiryStatus,
    InquiryUpdate,
    StoredListing,
    VisitSlot,
)
from .notify import Mailer

MADRID = ZoneInfo("Europe/Madrid")

TRANSITIONS: dict[str, set[str]] = {
    "draft": {"sent", "manual_pending", "cancelled"},
    "manual_pending": {"sent", "cancelled"},
    "sent": {"replied", "visit_scheduled", "rejected", "cancelled"},
    "replied": {"visit_scheduled", "rejected", "cancelled"},
    "visit_scheduled": {"visit_scheduled", "visited", "rejected", "cancelled"},
    "visited": {"applied", "rejected", "cancelled"},
    "applied": {"accepted", "rejected", "cancelled"},
    "accepted": set(),
    "rejected": set(),
    "cancelled": set(),
}


class BookingError(Exception):
    pass


_WEEKDAYS = {
    "es": ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"],
    "ca": ["dilluns", "dimarts", "dimecres", "dijous", "divendres", "dissabte", "diumenge"],
    "en": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"],
}

_T = {
    "es": {
        "subject": "Interés en el piso: {title}",
        "greeting": "Hola,",
        "intro": "Me interesa el inmueble que tienen anunciado{price}: {url}",
        "ask": "¿Sigue disponible? Me gustaría concertar una visita.",
        "slots": "Tengo disponibilidad:",
        "about": "Sobre mí:",
        "occupation": "Profesión: {v}",
        "income": "Ingresos netos: {v} €/mes",
        "occupants": "Ocupantes: {v}",
        "pets": "Mascotas: {v}",
        "no_pets": "Sin mascotas",
        "move_in": "Fecha de entrada deseada: {v}",
        "lease": "Duración del contrato: {v} meses",
        "nie": "Tengo NIE",
        "docs": "Documentación disponible: {v}",
        "bye": "Un saludo,",
        "per_month": " por {v} €/mes",
    },
    "ca": {
        "subject": "Interès en el pis: {title}",
        "greeting": "Hola,",
        "intro": "M'interessa l'immoble que teniu anunciat{price}: {url}",
        "ask": "Encara està disponible? M'agradaria concertar una visita.",
        "slots": "Tinc disponibilitat:",
        "about": "Sobre mi:",
        "occupation": "Professió: {v}",
        "income": "Ingressos nets: {v} €/mes",
        "occupants": "Ocupants: {v}",
        "pets": "Mascotes: {v}",
        "no_pets": "Sense mascotes",
        "move_in": "Data d'entrada desitjada: {v}",
        "lease": "Durada del contracte: {v} mesos",
        "nie": "Tinc NIE",
        "docs": "Documentació disponible: {v}",
        "bye": "Salutacions,",
        "per_month": " per {v} €/mes",
    },
    "en": {
        "subject": "Enquiry about the flat: {title}",
        "greeting": "Hello,",
        "intro": "I'm interested in the property you have listed{price}: {url}",
        "ask": "Is it still available? I'd like to arrange a viewing.",
        "slots": "I'm available:",
        "about": "About me:",
        "occupation": "Occupation: {v}",
        "income": "Net income: {v} €/month",
        "occupants": "Occupants: {v}",
        "pets": "Pets: {v}",
        "no_pets": "No pets",
        "move_in": "Desired move-in date: {v}",
        "lease": "Lease length: {v} months",
        "nie": "I have an NIE",
        "docs": "Documents ready: {v}",
        "bye": "Best regards,",
        "per_month": " for {v} €/month",
    },
}


def _local(dt: datetime) -> datetime:
    return dt.replace(tzinfo=MADRID) if dt.tzinfo is None else dt.astimezone(MADRID)


def format_slot(slot: VisitSlot, lang: str) -> str:
    start = _local(slot.start)
    text = f"{_WEEKDAYS[lang][start.weekday()]} {start:%d/%m} {start:%H:%M}"
    if slot.end:
        text += f"–{_local(slot.end):%H:%M}"
    return text


def compose_message(
    listing: StoredListing,
    profile: ApplicantProfile,
    lang: str,
    slots: list[VisitSlot],
    custom_note: str | None = None,
) -> tuple[str, str]:
    t = _T[lang]
    title = listing.title or listing.address or listing.url
    price = t["per_month"].format(v=f"{listing.price:,.0f}".replace(",", ".")) if listing.price else ""
    lines = [t["greeting"], "", t["intro"].format(price=price, url=listing.url), "", t["ask"]]
    if slots:
        lines += ["", t["slots"]] + [f"- {format_slot(s, lang)}" for s in slots]
    if custom_note:
        lines += ["", custom_note.strip()]

    about = []
    if profile.occupation:
        about.append(t["occupation"].format(v=profile.occupation))
    if profile.monthly_net_income:
        about.append(t["income"].format(v=f"{profile.monthly_net_income:,}".replace(",", ".")))
    about.append(t["occupants"].format(v=profile.occupants))
    about.append(t["pets"].format(v=profile.pets) if profile.pets else t["no_pets"])
    if profile.move_in_date:
        about.append(t["move_in"].format(v=profile.move_in_date.strftime("%d/%m/%Y")))
    if profile.lease_months:
        about.append(t["lease"].format(v=profile.lease_months))
    if profile.has_nie:
        about.append(t["nie"])
    if profile.documents_ready:
        about.append(t["docs"].format(v=", ".join(profile.documents_ready)))
    if profile.extra:
        about.append(profile.extra)
    lines += ["", t["about"]] + [f"- {a}" for a in about]

    signature = [x for x in (profile.full_name, profile.phone, profile.email) if x]
    lines += ["", t["bye"]] + signature
    return t["subject"].format(title=title[:80]), "\n".join(lines)


class BookingService:
    def __init__(self, db: Database, mailer: Mailer):
        self.db = db
        self.mailer = mailer

    def create(self, req: InquiryIn) -> Inquiry:
        listing = self.db.get_listing(req.listing_id)
        if listing is None:
            raise BookingError(f"listing {req.listing_id} not found")
        subject, message = compose_message(
            listing, self.db.get_profile(), req.language, req.visit_slots, req.custom_note
        )
        return self.db.create_inquiry(
            {
                "listing_id": listing.id,
                "status": "draft",
                "language": req.language,
                "subject": subject,
                "message": message,
                "recipient": req.recipient or listing.contact_email,
                "contact_url": listing.url,
                "visit_slots": req.visit_slots,
            }
        )

    def _transition(self, inquiry: Inquiry, status: InquiryStatus, note: str | None = None) -> None:
        if status not in TRANSITIONS[inquiry.status]:
            raise BookingError(f"cannot go from {inquiry.status!r} to {status!r}")
        inquiry.status = status
        inquiry.events.append(InquiryEvent(at=now(), status=status, note=note))

    async def send(self, inquiry_id: int) -> Inquiry:
        inquiry = self._get(inquiry_id)
        if inquiry.status != "draft":
            raise BookingError(f"only drafts can be sent (status is {inquiry.status!r})")
        profile = self.db.get_profile()
        if not profile.full_name or not (profile.email or profile.phone):
            raise BookingError("fill in your profile (name + email or phone) before contacting agencies")
        if inquiry.recipient and self.mailer.configured:
            await self.mailer.send(inquiry.recipient, inquiry.subject, inquiry.message, reply_to=profile.email or None)
            self._transition(inquiry, "sent", f"emailed {inquiry.recipient}")
        else:
            reason = "no agency email known" if not inquiry.recipient else "email not configured"
            self._transition(inquiry, "manual_pending", f"{reason}: paste the message at {inquiry.contact_url}")
        return self.db.save_inquiry(inquiry)

    def update(self, inquiry_id: int, upd: InquiryUpdate) -> Inquiry:
        inquiry = self._get(inquiry_id)
        if upd.message is not None or upd.recipient is not None:
            if inquiry.status != "draft":
                raise BookingError("message/recipient can only be edited while the inquiry is a draft")
            inquiry.message = upd.message if upd.message is not None else inquiry.message
            inquiry.recipient = upd.recipient if upd.recipient is not None else inquiry.recipient
        if upd.visit_at is not None:
            inquiry.visit_at = upd.visit_at
            if upd.status is None and inquiry.status != "visit_scheduled":
                upd.status = "visit_scheduled"
        if upd.status is not None:
            if upd.status == "visit_scheduled" and inquiry.visit_at is None:
                raise BookingError("set visit_at when scheduling a visit")
            self._transition(inquiry, upd.status, upd.note)
        elif upd.note:
            inquiry.notes = f"{inquiry.notes}\n{upd.note}" if inquiry.notes else upd.note
        return self.db.save_inquiry(inquiry)

    def _get(self, inquiry_id: int) -> Inquiry:
        inquiry = self.db.get_inquiry(inquiry_id)
        if inquiry is None:
            raise BookingError(f"inquiry {inquiry_id} not found")
        return inquiry

    def visit_ics(self, inquiry_id: int) -> str:
        inquiry = self._get(inquiry_id)
        if inquiry.visit_at is None:
            raise BookingError("no visit scheduled")
        listing = self.db.get_listing(inquiry.listing_id)

        def esc(s: str) -> str:
            return s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")

        start = _local(inquiry.visit_at).astimezone(timezone.utc)
        end = start + timedelta(minutes=30)
        fmt = "%Y%m%dT%H%M%SZ"
        location = listing.address or listing.neighborhood or "" if listing else ""
        lines = [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "PRODID:-//mira-flats//EN",
            "BEGIN:VEVENT",
            f"UID:inquiry-{inquiry.id}@mira-flats",
            f"DTSTAMP:{now().strftime(fmt)}",
            f"DTSTART:{start.strftime(fmt)}",
            f"DTEND:{end.strftime(fmt)}",
            f"SUMMARY:{esc('Flat viewing: ' + (listing.title if listing else ''))}",
            f"LOCATION:{esc(location)}",
            f"DESCRIPTION:{esc(inquiry.contact_url)}",
            f"URL:{inquiry.contact_url}",
            "END:VEVENT",
            "END:VCALENDAR",
        ]
        return "\r\n".join(lines) + "\r\n"
