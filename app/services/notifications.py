"""Telegram messages: formatting and delivery with tracking.

A listing is marked SENT only after Telegram returns the sent message.
Failures are recorded and retried on the next cycle (up to
MAX_NOTIFICATION_ATTEMPTS). Each product goes to its own chat or topic."""
from __future__ import annotations

import asyncio
import html
import logging
import unicodedata
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Callable
from zoneinfo import ZoneInfo

import httpx
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup

from app.config.brands import BrandsConfig
from app.database.models import Listing
from app.database.repository import Repository
from app.marketplaces.base import MARKETPLACE_LABELS, MARKETPLACE_TAGS
from app.services.currency import CurrencyService, RateSet

log = logging.getLogger(__name__)

JST = timezone(timedelta(hours=9))
CAPTION_LIMIT = 1024
CURRENCY_LINES = {"USD": ("🇺🇸", "$"), "GEL": ("🇬🇪", "₾"), "EUR": ("🇪🇺", "€")}
CURRENCY_SIGNS = {"JPY": ("💴", "¥"), "CNY": ("💴", "¥")}

Destination = tuple[str, int | None]  # chat id, topic id


def fmt_price(v: int | None, currency: str = "JPY") -> str:
    if v is None:
        return "—"
    return f"{CURRENCY_SIGNS.get(currency, ('', ''))[1]}{v:,} {currency}"


def fmt_money(v: Decimal) -> str:
    return f"{v:,.2f}"


def _jst(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc).astimezone(JST).strftime("%Y-%m-%d %H:%M JST")


def local_time(dt: datetime | None, tz: ZoneInfo, fmt: str = "%d %b %H:%M") -> str | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc).astimezone(tz).strftime(fmt)


def hashtag(name: str) -> str:
    """'Louis Vuitton' -> #LouisVuitton, 'Hermès' -> #Hermes"""
    plain = unicodedata.normalize("NFKD", name.title())
    return "#" + "".join(ch for ch in plain if ch.isascii() and ch.isalnum())


class Formatter:
    def __init__(self, config: Callable[[], BrandsConfig], currency: CurrencyService, tz: ZoneInfo):
        self.config = config
        self.currency = currency
        self.tz = tz

    def names(self, listing: Listing) -> tuple[str, str, str]:
        """(brand name, product name, product emoji)"""
        cfg = self.config()
        brand = cfg.brands.get(listing.brand)
        product = cfg.products.get(listing.product or "")
        return (brand.display_name if brand else listing.brand,
                product.display_name if product else (listing.product or "Item"),
                product.emoji if product else "🛍")

    def listing(self, listing: Listing, rates: RateSet | None, test: bool = False) -> str:
        emoji, label = MARKETPLACE_LABELS.get(listing.marketplace, ("⚪", listing.marketplace.upper()))
        brand_name, product_name, product_emoji = self.names(listing)
        e = html.escape
        headline = f"NEW {product_name.upper()} FOUND"
        lines = [f"{emoji} <b>{label}</b>", "🧪 <b>TEST MESSAGE</b>" if test else f"{product_emoji} <b>{headline}</b>", ""]
        lines.append(f"<b>Brand:</b> {e(brand_name.upper())}")
        if listing.model:
            lines.append(f"<b>Model:</b> {e(listing.model)}")
        lines.append("")
        price_label = "Current bid" if listing.is_auction else "Price"
        sign = CURRENCY_SIGNS.get(listing.currency, ("💴", ""))[0]
        lines.append(f"{sign} <b>{price_label}:</b> {fmt_price(listing.price, listing.currency)}")
        converted = self.currency.convert(listing.price, listing.currency, rates)
        if converted:
            for code, value in converted.items():
                flag, sym = CURRENCY_LINES.get(code, ("💱", ""))
                lines.append(f"{flag} <b>{code}:</b> ~{sym}{fmt_money(value)}")
        elif listing.price is not None:
            lines.append("💱 <i>Currency conversion temporarily unavailable</i>")
        if listing.buy_now and listing.buy_now != listing.price:
            lines.append(f"🛒 <b>Buy now:</b> {fmt_price(listing.buy_now, listing.currency)}")
        if listing.is_auction and listing.ends_at:
            bids = f" · {listing.bid_count} bids" if listing.bid_count is not None else ""
            lines.append(f"⏰ <b>Auction ends:</b> {local_time(listing.ends_at, self.tz)} (Tbilisi){bids}")
        lines.append("")
        if listing.condition:
            lines.append(f"<b>Condition:</b> {e(listing.condition)}")
        published = _jst(listing.published_at)
        if published:
            lines.append(f"<b>Listed:</b> {published}")
        if converted and rates:
            lines.append(f"<i>≈ approximate, {e(rates.source)} rate {e(rates.rate_date or '')}</i>".replace(" </i>", "</i>"))
        tags = " ".join(t for t in (hashtag(brand_name), hashtag(product_name),
                                    MARKETPLACE_TAGS.get(listing.marketplace, "")) if t)
        head = "\n".join(lines)
        title = e(listing.title)
        room = CAPTION_LIMIT - len(head) - len(tags) - 24
        if len(title) > room:
            title = title[: max(room - 1, 20)] + "…"
        return f"{head}\n\n<b>Title:</b> {title}\n\n{tags}"


def listing_keyboard(listing: Listing) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text="🔗 VIEW ORIGINAL LISTING", url=listing.canonical_url)]]
    if listing.is_auction and listing.ends_at and listing.id:
        rows.append([InlineKeyboardButton(text="🔔 Remind me before it ends", callback_data=f"rem:{listing.id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


MAX_PHOTO_BYTES = 10_000_000  # Telegram photo upload limit


class PhotoFetcher:
    """Downloads listing photos so they can be uploaded to Telegram as files."""

    def __init__(self, user_agent: str, timeout: float = 15.0):
        self._client = httpx.AsyncClient(timeout=timeout, follow_redirects=True,
                                         headers={"User-Agent": user_agent})

    async def __call__(self, url: str) -> bytes | None:
        try:
            r = await self._client.get(url)
        except httpx.HTTPError as e:
            log.info("photo download failed", extra={"url": url, "error": repr(e)})
            return None
        ctype = r.headers.get("content-type", "")
        if r.status_code != 200 or not ctype.startswith("image/") or len(r.content) > MAX_PHOTO_BYTES:
            log.info("photo not usable", extra={"url": url, "status": r.status_code, "type": ctype})
            return None
        return r.content

    async def close(self) -> None:
        await self._client.aclose()


class Notifier:
    def __init__(self, bot, routes: Callable[[str], Destination], repo: Repository,
                 currency: CurrencyService, formatter: Formatter, max_attempts: int, delay: float,
                 photo_fetcher=None):
        self.bot = bot
        self.routes = routes  # product key -> (chat id, topic id)
        self.photo_fetcher = photo_fetcher  # async (url) -> bytes | None
        self.repo = repo
        self.currency = currency
        self.formatter = formatter
        self.max_attempts = max_attempts
        self.delay = delay
        self._lock = asyncio.Lock()

    async def send(self, listing: Listing, rates: RateSet | None, test: bool = False) -> int:
        """Send one message to the listing's product chat. Returns Telegram message_id."""
        chat_id, topic = self.routes(listing.product or "")
        text = self.formatter.listing(listing, rates, test=test)
        kb = listing_keyboard(listing)
        if listing.image_url:
            # Marketplace image hosts may refuse Telegram's servers, so the photo is
            # downloaded here and uploaded as a file. Only if that fails is the URL tried.
            data = await self.photo_fetcher(listing.image_url) if self.photo_fetcher else None
            photo = BufferedInputFile(data, filename="item.jpg") if data else listing.image_url
            try:
                msg = await self.bot.send_photo(chat_id, photo=photo, caption=text, reply_markup=kb,
                                                message_thread_id=topic)
                return msg.message_id
            except TelegramBadRequest as e:
                if "thread" in str(e).lower() or "chat not found" in str(e).lower():
                    raise  # wrong destination: a text message would fail the same way
                log.info("photo rejected, sending text", extra={"listing_id": listing.id, "error": str(e)})
        msg = await self.bot.send_message(chat_id, text=text, reply_markup=kb, message_thread_id=topic,
                                          link_preview_options={"is_disabled": True})
        return msg.message_id

    async def flush(self, marketplace: str) -> int:
        """Send every pending/failed listing of this marketplace. Returns sent count."""
        async with self._lock:
            listings = await self.repo.listings_to_notify(marketplace, self.max_attempts)
            if not listings:
                return 0
            rates = await self.currency.latest()
            sent = 0
            for listing in listings:
                if not await self.repo.claim(listing.id):
                    continue  # someone else took it
                chat_id = "?"
                try:
                    chat_id = self.routes(listing.product or "")[0]
                    message_id = await self.send(listing, rates)
                except TelegramRetryAfter as e:
                    # Telegram asked us to slow down: not a failed attempt, try next cycle.
                    await self.repo.release_claim(listing.id)
                    log.warning("telegram rate limit", extra={"retry_after": e.retry_after})
                    await asyncio.sleep(min(e.retry_after, 60))
                    break
                except Exception as e:
                    status = await self.repo.mark_failed(listing.id, chat_id, repr(e), self.max_attempts)
                    log.warning("notification failed", extra={"listing_id": listing.id, "status": status,
                                                               "error": repr(e)})
                    continue
                conv = self.currency.convert(listing.price, listing.currency, rates)
                await self.repo.mark_sent(
                    listing.id, chat_id, message_id,
                    usd=float(conv["USD"]) if "USD" in conv else None,
                    gel=float(conv["GEL"]) if "GEL" in conv else None,
                )
                sent += 1
                log.info("notification sent", extra={"listing_id": listing.id, "marketplace": marketplace})
                if self.delay:
                    await asyncio.sleep(self.delay)
            return sent

