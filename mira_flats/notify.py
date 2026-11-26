"""Outgoing email (used for agency inquiries and alerts) and alert channels."""

from __future__ import annotations

import asyncio
import logging
import smtplib
from dataclasses import dataclass, field
from email.message import EmailMessage

import httpx

from .config import Settings
from .models import NotifyChannels, StoredListing

log = logging.getLogger(__name__)


@dataclass
class SentEmail:
    to: str
    subject: str
    body: str
    reply_to: str | None = None


@dataclass
class Mailer:
    settings: Settings
    outbox: list[SentEmail] = field(default_factory=list)  # every email "sent" (also in dry-run mode)

    @property
    def configured(self) -> bool:
        return self.settings.email_dry_run or bool(self.settings.smtp_host and self.settings.smtp_from)

    async def send(self, to: str, subject: str, body: str, reply_to: str | None = None) -> None:
        if not self.configured:
            raise RuntimeError("Email is not configured: set SMTP_HOST/SMTP_FROM (or EMAIL_DRY_RUN=true)")
        self.outbox.append(SentEmail(to, subject, body, reply_to))
        if self.settings.email_dry_run:
            log.info("[dry-run] email to %s: %s", to, subject)
            return
        await asyncio.to_thread(self._send_sync, to, subject, body, reply_to)

    def _send_sync(self, to: str, subject: str, body: str, reply_to: str | None) -> None:
        s = self.settings
        msg = EmailMessage()
        msg["From"] = s.smtp_from
        msg["To"] = to
        msg["Subject"] = subject
        if reply_to:
            msg["Reply-To"] = reply_to
        msg.set_content(body)
        with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=30) as smtp:
            if s.smtp_starttls:
                smtp.starttls()
            if s.smtp_user:
                smtp.login(s.smtp_user, s.smtp_password or "")
            smtp.send_message(msg)


def format_listing_line(l: StoredListing) -> str:
    bits = [f"{l.price:,.0f} €" if l.price else "price n/a"]
    if l.size_m2:
        bits.append(f"{l.size_m2:.0f} m²")
    if l.bedrooms is not None:
        bits.append("studio" if l.bedrooms == 0 else f"{l.bedrooms} bd")
    where = l.neighborhood or l.district or l.address or ""
    if where:
        bits.append(where)
    deal = ""
    if l.eur_per_m2 and l.district_median_eur_per_m2:
        pct = (l.eur_per_m2 / l.district_median_eur_per_m2 - 1) * 100
        deal = f" ({pct:+.0f}% vs district €/m²)"
    return f"• {' · '.join(bits)}{deal}\n  {l.title[:90]}\n  {l.url}  [{l.source}]"


class Notifier:
    def __init__(self, settings: Settings, mailer: Mailer, transport: httpx.AsyncBaseTransport | None = None):
        self.settings = settings
        self.mailer = mailer
        self._transport = transport

    async def new_listings(self, channels: NotifyChannels, search_name: str, listings: list[StoredListing]) -> None:
        if not listings:
            return
        subject = f"[Mira Flats] {len(listings)} new for “{search_name}”"
        body = "\n\n".join(format_listing_line(l) for l in listings)
        tasks = []
        if channels.email and self.mailer.configured:
            tasks.append(self.mailer.send(channels.email, subject, body))
        async with httpx.AsyncClient(timeout=15, transport=self._transport) as client:
            if channels.webhook_url:
                tasks.append(
                    client.post(
                        channels.webhook_url,
                        json={
                            "text": f"{subject}\n\n{body}",  # Slack/Discord-compatible field
                            "search": search_name,
                            "listings": [l.model_dump(mode="json") for l in listings],
                        },
                    )
                )
            if channels.telegram_chat_id and self.settings.telegram_bot_token:
                tasks.append(
                    client.post(
                        f"https://api.telegram.org/bot{self.settings.telegram_bot_token}/sendMessage",
                        json={
                            "chat_id": channels.telegram_chat_id,
                            "text": f"{subject}\n\n{body}"[:4000],
                            "disable_web_page_preview": True,
                        },
                    )
                )
            for result in await asyncio.gather(*tasks, return_exceptions=True):
                if isinstance(result, Exception):
                    log.warning("notification failed: %s", result)
