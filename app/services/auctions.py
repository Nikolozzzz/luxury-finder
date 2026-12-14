"""Yahoo "tomorrow's auctions" list and the 🔔 reminders.

Once a day (AUCTIONS_DIGEST_TIME, local time) every Yahoo search is read
ending-soonest-first, page by page, until the auctions end after tomorrow.
Auctions of the monitored brands/products that end tomorrow (local date) are
posted to the auctions chat as a short list per product and brand, plus a CSV
file with all of them. A JobRun row per date makes sure a restart never sends
the same list twice.
"""
from __future__ import annotations

import asyncio
import csv
import html
import io
import logging
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Callable
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup

from app.config.brands import BrandsConfig, BrandsProvider
from app.database.models import Listing, NotificationStatus as S, utcnow
from app.database.repository import Repository
from app.marketplaces.base import MarketplaceBlocked, RawListing
from app.marketplaces.yahoo_auctions import PAGE_SIZE, PROXY_PREFIX, YahooAuctionsClient
from app.services.currency import CurrencyService
from app.services.deduplication import content_hash
from app.services.filtering import ListingFilter, extract_models
from app.services.notifications import Destination, fmt_money, hashtag, local_time
from app.services.search import build_queries

log = logging.getLogger(__name__)

JOB = "auctions_digest"
MESSAGE_LIMIT = 4096
ITEMS_PER_MESSAGE = 10  # one photo collage + caption per 10 auctions; also the 🔔 buttons under it
CAPTION_LIMIT = 1024  # Telegram's limit for a photo caption
TILE = 300            # collage tile, px


def tomorrow_window(now_utc: datetime, tz: ZoneInfo) -> tuple[date, datetime, datetime]:
    """(tomorrow's local date, start, end) with start/end as naive UTC."""
    local_today = now_utc.replace(tzinfo=timezone.utc).astimezone(tz).date()
    day = local_today + timedelta(days=1)
    start = datetime.combine(day, time.min, tz).astimezone(timezone.utc).replace(tzinfo=None)
    end = datetime.combine(day + timedelta(days=1), time.min, tz).astimezone(timezone.utc).replace(tzinfo=None)
    return day, start, end


@dataclass
class DigestResult:
    day: date | None = None
    pages: int = 0
    found: int = 0
    items: list[Listing] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    blocked: bool = False


@dataclass
class DigestMessage:
    text: str
    keyboard: InlineKeyboardMarkup
    items: list[tuple[int, Listing]]  # (number shown in the list, auction)


_TAG_RE = re.compile(r"<[^>]+>")


def _visible_len(text: str) -> int:
    return len(html.unescape(_TAG_RE.sub("", text)))


def _collage(numbers: list[int], photos: list[bytes | None]) -> bytes:
    from PIL import Image, ImageDraw, ImageFont, ImageOps

    cols = 5 if len(numbers) > 4 else len(numbers)
    rows = -(-len(numbers) // cols)
    gap = 6
    sheet = Image.new("RGB", (cols * TILE + (cols - 1) * gap, rows * TILE + (rows - 1) * gap), "white")
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default(size=44)
    for i, (n, data) in enumerate(zip(numbers, photos)):
        x, y = (i % cols) * (TILE + gap), (i // cols) * (TILE + gap)
        tile = None
        if data:
            try:
                tile = ImageOps.fit(Image.open(io.BytesIO(data)).convert("RGB"), (TILE, TILE))
            except Exception:
                tile = None
        if tile is None:
            tile = Image.new("RGB", (TILE, TILE), (225, 225, 225))
        sheet.paste(tile, (x, y))
        label = str(n)
        box = draw.textbbox((0, 0), label, font=font)
        w, h = box[2] - box[0], box[3] - box[1]
        draw.rounded_rectangle((x + 8, y + 8, x + 8 + w + 24, y + 8 + h + 22), radius=12, fill=(20, 20, 20))
        draw.text((x + 20 - box[0], y + 19 - box[1]), label, font=font, fill="white")
    out = io.BytesIO()
    sheet.save(out, "JPEG", quality=82)
    return out.getvalue()


def thumbnail(url: str) -> str:
    """Yahoo's own 300px resize proxy: ~10 KB instead of ~60 KB, so a 3 000-photo page stays quick."""
    if url.startswith("https://auctions.c.yimg.jp/"):
        return f"{PROXY_PREFIX}{url[len('https://'):]}?w=300&h=300"
    return url


class AuctionsDigest:
    def __init__(self, client: YahooAuctionsClient, repo: Repository, brands: BrandsProvider,
                 currency: CurrencyService, bot, destination: Callable[[], Destination], tz: ZoneInfo,
                 max_pages: int, max_messages: int, request_delay: float, photo_fetcher=None):
        self.client = client
        self.repo = repo
        self.brands = brands
        self.currency = currency
        self.bot = bot
        self.destination = destination
        self.tz = tz
        self.max_pages = max_pages
        self.max_messages = max_messages
        self.request_delay = request_delay
        self.photo_fetcher = photo_fetcher  # async (url) -> bytes | None
        self._lock = asyncio.Lock()

    # ---------- collect ----------
    async def collect(self, now: datetime | None = None) -> DigestResult:
        now = now or utcnow()
        config = self.brands.get()
        filt = ListingFilter(config)
        day, start, end = tomorrow_window(now, self.tz)
        result = DigestResult(day=day)
        seen: dict[str, tuple[RawListing, str, str]] = {}
        for q in build_queries(config, "yahoo"):
            for page in range(self.max_pages):
                if result.pages and self.request_delay:
                    await asyncio.sleep(self.request_delay)
                try:
                    items = await self.client.search_ending(q.keyword, offset=page * PAGE_SIZE + 1)
                except MarketplaceBlocked as e:
                    result.errors.append(str(e))
                    result.blocked = True
                    return await self._store(result, seen, config)
                except Exception as e:
                    result.errors.append(f"{q.keyword} p{page + 1}: {e}")
                    break
                result.pages += 1
                result.found += len(items)
                for raw in items:
                    if not raw.is_auction or raw.ends_at is None or not (start <= raw.ends_at < end):
                        continue
                    if raw.external_id in seen:
                        continue
                    verdict = filt.check(raw, expected_brand=q.brand_key)
                    if verdict.accepted:
                        seen[raw.external_id] = (raw, verdict.brand_key, verdict.product)
                ends = [r.ends_at for r in items if r.ends_at]
                if len(items) < PAGE_SIZE or (ends and max(ends) >= end):
                    break  # past tomorrow (or no more results)
            else:
                result.errors.append(f"{q.keyword}: stopped at {self.max_pages} pages")
        return await self._store(result, seen, config)

    async def _store(self, result: DigestResult, seen, config: BrandsConfig) -> DigestResult:
        for ext_id, (raw, brand_key, product) in seen.items():
            models = extract_models(raw.title, config.brands.get(brand_key))
            row = await self.repo.get_or_insert({
                "marketplace": "yahoo", "external_listing_id": ext_id, "canonical_url": raw.url,
                "brand": brand_key, "product": product, "model": models[0] if models else None,
                "title": raw.title, "price": raw.price, "currency": raw.currency, "buy_now": raw.buy_now,
                "is_auction": True, "ends_at": raw.ends_at, "bid_count": raw.bid_count,
                "image_url": raw.image_url, "condition": raw.condition, "published_at": raw.published_at,
                "first_seen_at": utcnow(), "notification_status": S.DIGEST, "notify_attempts": 0,
                "content_hash": content_hash(brand_key, raw.title, raw.price),
            })
            if row is not None:
                result.items.append(row)
        result.items.sort(key=lambda l: (l.ends_at, l.id))
        return result

    # ---------- format ----------
    def _line(self, n: int, l: Listing, rates, title_len: int = 34) -> str:
        gel = self.currency.convert(l.price, l.currency, rates).get("GEL")
        price = f"¥{l.price:,}" if l.price is not None else "—"
        if gel is not None:
            price += f" ≈₾{gel:,.0f}"
        bids = f" · {l.bid_count} bids" if l.bid_count else ""
        title = html.escape(l.title[:title_len] + ("…" if len(l.title) > title_len else ""))
        return (f"<b>{n}.</b> {local_time(l.ends_at, self.tz, '%H:%M')} · {price}{bids}\n"
                f"<a href=\"{html.escape(l.canonical_url)}\">{title}</a>")

    def _caption(self, head: str, numbered: list[tuple[int, Listing]], tail: str, rates) -> str:
        """Fit the caption into Telegram's 1024 visible characters by shortening titles."""
        for title_len in (34, 24, 14, 0):
            text = head + "\n".join(self._line(n, l, rates, title_len) for n, l in numbered) + tail
            if _visible_len(text) <= CAPTION_LIMIT:
                return text
        return text

    def build_messages(self, result: DigestResult, rates) -> tuple[list[DigestMessage], int]:
        """Messages (caption, 🔔 buttons, the auctions in it) grouped by product → brand, and how many they hold."""
        config = self.brands.get()
        groups: dict[tuple[str, str], list[Listing]] = defaultdict(list)
        for l in result.items:
            groups[(l.product or "", l.brand)].append(l)
        order_p = {p: i for i, p in enumerate(config.products)}
        order_b = {b: i for i, b in enumerate(config.brands)}
        messages: list[DigestMessage] = []
        shown = 0
        for (product, brand), items in sorted(groups.items(), key=lambda kv: (order_p.get(kv[0][0], 99),
                                                                               order_b.get(kv[0][1], 99))):
            p = config.products.get(product)
            b = config.brands.get(brand)
            pname, bname = (p.display_name if p else product), (b.display_name if b else brand)
            emoji = p.emoji if p else "🛍"
            for chunk_start in range(0, len(items), ITEMS_PER_MESSAGE):
                if len(messages) >= self.max_messages:
                    return messages, shown
                chunk = items[chunk_start:chunk_start + ITEMS_PER_MESSAGE]
                # numbers restart at 1 in every message, so photo badges and 🔔 buttons stay short (🔔 1 … 🔔 10)
                numbered = list(enumerate(chunk, start=1))
                head = (f"{emoji} <b>{html.escape(pname)} · {html.escape(bname)}</b> "
                        f"{chunk_start + 1}–{chunk_start + len(chunk)} of {len(items)}\n")
                tail = f"\n{hashtag(bname)} {hashtag(pname)} #Yahoo"
                buttons = [InlineKeyboardButton(text=f"🔔 {n}", callback_data=f"rem:{l.id}") for n, l in numbered]
                kb = InlineKeyboardMarkup(inline_keyboard=[buttons[i:i + 5] for i in range(0, len(buttons), 5)])
                messages.append(DigestMessage(self._caption(head, numbered, tail, rates), kb, numbered))
                shown += len(chunk)
        return messages, shown

    async def build_collage(self, numbered: list[tuple[int, Listing]]) -> bytes | None:
        """One JPEG: the auctions' photos in a grid, each with its number. None if no photo could be loaded."""
        if not self.photo_fetcher:
            return None

        async def fetch(l: Listing) -> bytes | None:
            if not l.image_url:
                return None
            try:
                return await self.photo_fetcher(thumbnail(l.image_url))
            except Exception:
                return None

        photos = await asyncio.gather(*(fetch(l) for _, l in numbered))
        if not any(photos):
            return None
        return await asyncio.to_thread(_collage, [n for n, _ in numbered], list(photos))

    def build_csv(self, result: DigestResult, rates) -> bytes:
        config = self.brands.get()
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["ends (Tbilisi)", "ends (Japan)", "product", "brand", "title", "current bid JPY",
                    "≈ GEL", "≈ USD", "buy now JPY", "bids", "condition", "url", "photo"])
        for l in result.items:
            conv = self.currency.convert(l.price, l.currency, rates)
            p, b = config.products.get(l.product or ""), config.brands.get(l.brand)
            w.writerow([local_time(l.ends_at, self.tz, "%Y-%m-%d %H:%M"),
                        local_time(l.ends_at, ZoneInfo("Asia/Tokyo"), "%Y-%m-%d %H:%M"),
                        p.display_name if p else l.product, b.display_name if b else l.brand, l.title,
                        l.price or "", conv.get("GEL", ""), conv.get("USD", ""), l.buy_now or "",
                        l.bid_count if l.bid_count is not None else "", l.condition or "", l.canonical_url,
                        l.image_url or ""])
        return ("﻿" + buf.getvalue()).encode("utf-8")  # BOM so Excel opens Japanese text correctly

    # ---------- send ----------
    async def run(self, force: bool = False) -> DigestResult | None:
        """The scheduled job. Never raises. force=True (the /digest command) ignores the once-a-day guard."""
        if self._lock.locked():
            return None
        async with self._lock:
            day, _, _ = tomorrow_window(utcnow(), self.tz)
            run_key = day.isoformat()
            if not force and not await self.repo.claim_job(JOB, run_key):
                log.info("auctions digest already sent", extra={"day": run_key})
                return None
            try:
                result = await self.collect()
                await self.send(result)
            except Exception as e:
                log.exception("auctions digest failed")
                if not force:
                    await self.repo.finish_job(JOB, run_key, f"error: {e!r}")
                return None
            summary = f"{len(result.items)} auctions, {result.pages} pages, errors: {len(result.errors)}"
            if not force:
                await self.repo.finish_job(JOB, run_key, summary)
            log.info("auctions digest sent", extra={"day": run_key, "items": len(result.items),
                                                     "pages": result.pages, "errors": len(result.errors)})
            return result

    async def _call(self, fn, *args, **kwargs):
        for _ in range(5):
            try:
                return await fn(*args, **kwargs)
            except TelegramRetryAfter as e:
                await asyncio.sleep(min(e.retry_after, 60) + 1)
        return await fn(*args, **kwargs)

    async def send(self, result: DigestResult) -> None:
        chat_id, topic = self.destination()
        rates = await self.currency.latest()
        day = result.day.strftime("%a %d %b") if result.day else "tomorrow"
        counts: dict[str, int] = defaultdict(int)
        config = self.brands.get()
        for l in result.items:
            p = config.products.get(l.product or "")
            counts[f"{p.emoji} {p.display_name}" if p else (l.product or "?")] += 1
        messages, shown = self.build_messages(result, rates)
        lines = [f"⏰ <b>YAHOO AUCTIONS ENDING TOMORROW — {day}</b>", ""]
        lines += [f"{k}: <b>{v}</b>" for k, v in counts.items()] or ["No auctions of the monitored brands end tomorrow."]
        if result.items:
            lines += ["", "Times are Tbilisi time. Tap 🔔 + number to get a reminder before that auction ends."]
            if shown < len(result.items):
                lines.append(f"The messages below show {shown}; all {len(result.items)} are in the CSV file.")
            lines.append("Each photo's number matches the list under it.")
        if result.errors:
            lines += ["", f"⚠️ Incomplete: {html.escape(result.errors[0][:200])}"]
        await self._call(self.bot.send_message, chat_id, "\n".join(lines), message_thread_id=topic)
        for m in messages:
            collage = await self.build_collage(m.items)
            if collage:
                await self._call(self.bot.send_photo, chat_id, BufferedInputFile(collage, filename="auctions.jpg"),
                                 caption=m.text, reply_markup=m.keyboard, message_thread_id=topic)
            else:
                await self._call(self.bot.send_message, chat_id, m.text, reply_markup=m.keyboard,
                                 message_thread_id=topic, link_preview_options={"is_disabled": True})
            await asyncio.sleep(3)  # stay well under Telegram's 20 messages/minute per group
        if result.items:
            name = f"yahoo-auctions-{result.day.isoformat() if result.day else 'tomorrow'}.csv"
            await self._call(self.bot.send_document, chat_id,
                             BufferedInputFile(self.build_csv(result, rates), filename=name),
                             caption=f"📄 All {len(result.items)} auctions ending {day} (opens in Excel)",
                             message_thread_id=topic)


class Reminders:
    """Posts "@user, … ends in 60 min" in the auctions chat for every 🔔 pressed."""

    def __init__(self, repo: Repository, bot, destination: Callable[[], Destination], minutes_before: int,
                 tz: ZoneInfo):
        self.repo = repo
        self.bot = bot
        self.destination = destination
        self.minutes_before = minutes_before
        self.tz = tz

    def remind_at(self, ends_at: datetime) -> datetime:
        return ends_at - timedelta(minutes=self.minutes_before)

    async def run(self) -> int:
        """Scheduled every minute. Never raises."""
        sent = 0
        try:
            now = utcnow()
            due = await self.repo.due_reminders(now)
            if not due:
                return 0
            chat_id, topic = self.destination()
            for reminder, listing in due:
                if listing.ends_at and listing.ends_at > now:
                    left = int((listing.ends_at - now).total_seconds() // 60)
                    user = f'<a href="tg://user?id={reminder.user_id}">{html.escape(reminder.user_name)}</a>'
                    text = (f"🔔 {user}, this auction ends in <b>{left} min</b> "
                            f"({local_time(listing.ends_at, self.tz, '%H:%M')} Tbilisi):\n"
                            f"<a href=\"{html.escape(listing.canonical_url)}\">{html.escape(listing.title[:120])}</a>")
                    try:
                        await self.bot.send_message(chat_id, text, message_thread_id=topic,
                                                    link_preview_options={"is_disabled": True})
                    except TelegramRetryAfter as e:
                        await asyncio.sleep(min(e.retry_after, 30))
                        break  # the rest next minute
                    sent += 1
                await self.repo.mark_reminder_sent(reminder.id)  # also drops reminders for ended auctions
        except Exception:
            log.exception("reminders job failed")
        return sent
