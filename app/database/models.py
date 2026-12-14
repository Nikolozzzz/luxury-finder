"""SQLAlchemy models. All datetimes are naive UTC."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


class NotificationStatus:
    PENDING = "pending"          # waiting to be sent
    SENDING = "sending"          # claimed by a sender
    SENT = "sent"                # Telegram confirmed delivery
    FAILED = "failed"            # last attempt failed, will be retried
    GAVE_UP = "gave_up"          # too many failed attempts
    UNCERTAIN = "uncertain"      # process died mid-send; never resent (no duplicates)
    SEEDED = "seeded"            # seen on the very first scan, not announced
    STALE = "stale"              # published too long ago to be "new"
    DUPLICATE = "duplicate"      # same physical item already announced elsewhere
    DIGEST = "digest"            # older auction stored only for the "tomorrow's auctions" list

    RETRYABLE = (PENDING, FAILED)


class Listing(Base):
    __tablename__ = "listings"
    __table_args__ = (
        UniqueConstraint("marketplace", "external_listing_id", name="uq_listing_market_id"),
        UniqueConstraint("canonical_url", name="uq_listing_url"),
        Index("ix_listing_status", "marketplace", "notification_status"),
        Index("ix_listing_brand_seen", "brand", "first_seen_at"),
        Index("ix_listing_content_hash", "content_hash"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    marketplace: Mapped[str] = mapped_column(String(20))
    external_listing_id: Mapped[str] = mapped_column(String(64))
    canonical_url: Mapped[str] = mapped_column(String(300))
    brand: Mapped[str] = mapped_column(String(40))
    product: Mapped[str | None] = mapped_column(String(40))
    model: Mapped[str | None] = mapped_column(String(80))
    title: Mapped[str] = mapped_column(Text)
    price: Mapped[int | None] = mapped_column(Integer)
    currency: Mapped[str] = mapped_column(String(3), default="JPY")
    buy_now: Mapped[int | None] = mapped_column(Integer)
    is_auction: Mapped[bool] = mapped_column(Boolean, default=False)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime)
    bid_count: Mapped[int | None] = mapped_column(Integer)
    image_url: Mapped[str | None] = mapped_column(Text)
    condition: Mapped[str | None] = mapped_column(String(80))
    published_at: Mapped[datetime | None] = mapped_column(DateTime)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    notification_status: Mapped[str] = mapped_column(String(20), default=NotificationStatus.PENDING)
    notify_attempts: Mapped[int] = mapped_column(Integer, default=0)
    notified_at: Mapped[datetime | None] = mapped_column(DateTime)
    content_hash: Mapped[str] = mapped_column(String(64))
    image_hash: Mapped[str | None] = mapped_column(String(32))
    duplicate_of_id: Mapped[int | None] = mapped_column(ForeignKey("listings.id"))
    duplicate_score: Mapped[float | None] = mapped_column(Float)


class MonitoringState(Base):
    __tablename__ = "monitoring"

    marketplace: Mapped[str] = mapped_column(String(20), primary_key=True)
    last_scan_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_successful_scan_at: Mapped[datetime | None] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String(20), default="idle")
    error_message: Mapped[str | None] = mapped_column(Text)
    paused: Mapped[bool] = mapped_column(Boolean, default=False)
    consecutive_blocks: Mapped[int] = mapped_column(Integer, default=0)
    backoff_until: Mapped[datetime | None] = mapped_column(DateTime)


class NotificationHistory(Base):
    __tablename__ = "notification_history"
    __table_args__ = (Index("ix_notif_listing", "listing_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    listing_id: Mapped[int] = mapped_column(ForeignKey("listings.id"))
    telegram_chat_id: Mapped[str] = mapped_column(String(40))
    sent_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    status: Mapped[str] = mapped_column(String(20))
    error_message: Mapped[str | None] = mapped_column(Text)
    telegram_message_id: Mapped[int | None] = mapped_column(Integer)
    price_usd: Mapped[float | None] = mapped_column(Float)
    price_gel: Mapped[float | None] = mapped_column(Float)


class ExchangeRate(Base):
    """Rate = units of `quote` for 1 unit of `base`."""

    __tablename__ = "exchange_rates"
    __table_args__ = (Index("ix_rate_pair_time", "base", "quote", "fetched_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    base: Mapped[str] = mapped_column(String(3))
    quote: Mapped[str] = mapped_column(String(3))
    rate: Mapped[str] = mapped_column(String(40))  # Decimal as text, no float rounding
    source: Mapped[str] = mapped_column(String(40))
    rate_date: Mapped[str | None] = mapped_column(String(20))
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Reminder(Base):
    """"Remind me" pressed on an auction: one row per (listing, user)."""

    __tablename__ = "reminders"
    __table_args__ = (
        UniqueConstraint("listing_id", "user_id", name="uq_reminder_listing_user"),
        Index("ix_reminder_due", "sent", "remind_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    listing_id: Mapped[int] = mapped_column(ForeignKey("listings.id"))
    user_id: Mapped[int] = mapped_column(Integer)
    user_name: Mapped[str] = mapped_column(String(100))
    remind_at: Mapped[datetime] = mapped_column(DateTime)
    sent: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class JobRun(Base):
    """Once-a-day jobs (the auctions digest): one row per job and local date, so a
    restart never sends the same digest twice."""

    __tablename__ = "job_runs"

    job: Mapped[str] = mapped_column(String(40), primary_key=True)
    run_date: Mapped[str] = mapped_column(String(10), primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    result: Mapped[str | None] = mapped_column(Text)
