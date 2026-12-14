"""Runtime configuration, read from environment variables (and an optional .env file)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def load_dotenv(path: str | Path = ".env") -> None:
    """Minimal .env loader: KEY=VALUE lines, existing env vars win."""
    p = Path(path)
    if not p.is_file():
        return
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def _bool(name: str, default: bool) -> bool:
    value = _env(name)
    if value is None:
        return default
    return value.lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    db_path: str = "mira_flats.db"
    agencies_file: str | None = "agencies.json"

    # Idealista official API (request access at https://developers.idealista.com)
    idealista_api_key: str | None = None
    idealista_api_secret: str | None = None
    idealista_max_pages: int = 1  # the free API quota is small: every page is one request

    # Polite crawling of agency websites
    user_agent: str = "mira-flats/0.1 (personal apartment search)"
    min_request_interval: float = 3.0  # seconds between requests to the same host
    respect_robots: bool = True

    # Public mode: read-only site for visitors (no profile, inquiries, saved searches or
    # visitor-triggered fetching); listings are refreshed on a schedule instead.
    public_mode: bool = False
    # Refresh every source (rent and sale) every N hours in the background; 0 disables it.
    # Defaults to 6 in public mode.
    refresh_hours: float = 0

    # Background polling of saved searches; 0 disables it
    poll_interval_minutes: int = 0
    stale_after_days: int = 7

    # Outgoing email (inquiries to agencies + alerts)
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_user: str | None = None
    smtp_password: str | None = None
    smtp_from: str | None = None
    smtp_starttls: bool = True
    email_dry_run: bool = False  # log emails instead of sending them

    # Optional Telegram alerts
    telegram_bot_token: str | None = None

    # Browser notifications about new listings (Web Push). The contact push services see:
    # "mailto:you@example.com" or the site's https address (defaults to the latter).
    vapid_subject: str | None = None

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv()
        return cls(
            db_path=_env("MIRA_FLATS_DB", cls.db_path),
            agencies_file=_env("MIRA_FLATS_AGENCIES_FILE", cls.agencies_file),
            idealista_api_key=_env("IDEALISTA_API_KEY"),
            idealista_api_secret=_env("IDEALISTA_API_SECRET"),
            idealista_max_pages=int(_env("IDEALISTA_MAX_PAGES", "1")),
            user_agent=_env("MIRA_FLATS_USER_AGENT", cls.user_agent),
            min_request_interval=float(_env("MIRA_FLATS_MIN_REQUEST_INTERVAL", "3")),
            respect_robots=_bool("MIRA_FLATS_RESPECT_ROBOTS", True),
            public_mode=_bool("MIRA_FLATS_PUBLIC", False),
            refresh_hours=float(_env("MIRA_FLATS_REFRESH_HOURS", "6" if _bool("MIRA_FLATS_PUBLIC", False) else "0")),
            poll_interval_minutes=int(_env("MIRA_FLATS_POLL_MINUTES", "0")),
            stale_after_days=int(_env("MIRA_FLATS_STALE_AFTER_DAYS", "7")),
            smtp_host=_env("SMTP_HOST"),
            smtp_port=int(_env("SMTP_PORT", "587")),
            smtp_user=_env("SMTP_USER"),
            smtp_password=_env("SMTP_PASSWORD"),
            smtp_from=_env("SMTP_FROM"),
            smtp_starttls=_bool("SMTP_STARTTLS", True),
            email_dry_run=_bool("EMAIL_DRY_RUN", False),
            telegram_bot_token=_env("TELEGRAM_BOT_TOKEN"),
            vapid_subject=_env("MIRA_FLATS_VAPID_SUBJECT"),
        )
