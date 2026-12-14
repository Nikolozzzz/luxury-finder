"""Application settings, read from environment variables / .env."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Telegram: one bot for every marketplace
    bot_token: SecretStr | None = None
    telegram_admin_ids: str = ""  # comma separated user IDs
    # Where things go: "chat_id" or "chat_id:topic_id" (send /where in a topic to get it).
    # Empty = TELEGRAM_CHAT_ID.
    telegram_chat_id: str = ""
    chat_bags: str = ""
    chat_sunglasses: str = ""
    chat_auctions: str = ""
    chat_admin: str = ""

    # Marketplaces run as separate processes (python -m app.run_all)
    enabled_marketplaces: str = "mercari,yahoo"

    # Storage
    database_url: str = "sqlite:///data/luxuryfinder.db"
    brands_file: Path = PROJECT_ROOT / "config" / "brands.yaml"

    # Monitoring
    check_interval: int = Field(60, ge=30)
    request_delay_seconds: float = Field(1.0, ge=0)
    request_timeout_seconds: float = Field(25.0, gt=0)
    fetch_retries: int = Field(2, ge=0)
    max_listing_age_minutes: int = Field(30, ge=1)
    max_block_backoff_minutes: int = Field(30, ge=1)
    yahoo_sort_newest: bool = True  # see README: robots.txt of Yahoo disallows sort params
    user_agent: str = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
    )

    # Notifications
    max_notification_attempts: int = Field(5, ge=1)
    notify_delay_seconds: float = Field(3.0, ge=0)

    # Yahoo "tomorrow's auctions" list and reminders
    local_timezone: str = "Asia/Tbilisi"
    auctions_digest_enabled: bool = True
    auctions_digest_time: str = "20:00"         # local time
    auctions_digest_max_pages: int = Field(200, ge=1)   # per search, 100 auctions per page
    auctions_digest_max_messages: int = Field(30, ge=1)  # 10 auctions each; the full list is in the CSV file
    reminder_minutes_before: int = Field(60, ge=1)

    # Duplicate detection across marketplaces
    cross_dedup_enabled: bool = True
    cross_dedup_threshold: float = Field(0.8, gt=0, le=1.5)
    cross_dedup_window_days: int = Field(7, ge=1)
    image_hash_enabled: bool = True

    # Currency
    currency_refresh_minutes: int = Field(45, ge=5)
    currency_targets: str = "USD,GEL"

    # Logging
    log_level: str = "INFO"
    log_json: bool = True

    @field_validator("telegram_chat_id")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()

    @property
    def admin_ids(self) -> set[int]:
        return {int(x) for x in self.telegram_admin_ids.replace(" ", "").split(",") if x}

    @property
    def currency_target_list(self) -> list[str]:
        return [c.strip().upper() for c in self.currency_targets.split(",") if c.strip()]

    @property
    def async_database_url(self) -> str:
        url = self.database_url
        if url.startswith("sqlite:///"):
            return "sqlite+aiosqlite:///" + url[len("sqlite:///"):]
        return url

    @property
    def marketplace_list(self) -> list[str]:
        return [m.strip().lower() for m in self.enabled_marketplaces.split(",") if m.strip()]

    def destination(self, kind: str) -> tuple[str, int | None]:
        """(chat_id, topic_id) for bags / sunglasses / auctions / admin."""
        raw = (getattr(self, f"chat_{kind}", "") or self.telegram_chat_id).strip()
        if not raw:
            raise ValueError(f"CHAT_{kind.upper()} / TELEGRAM_CHAT_ID is not set")
        chat, _, topic = raw.partition(":")
        return chat.strip(), int(topic) if topic.strip() else None

    @property
    def digest_hour_minute(self) -> tuple[int, int]:
        h, _, m = self.auctions_digest_time.partition(":")
        return int(h), int(m or 0)


@lru_cache
def get_settings() -> Settings:
    return Settings()
