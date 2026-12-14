"""Wiring for the processes of the single Luxury Finder bot.

- one *bot* process: answers commands and 🔔 buttons, refreshes exchange rates,
  posts the daily Yahoo auctions list and the reminders;
- one *worker* process per marketplace: searches and posts new listings.

All processes use the same bot token and database. Only the bot process polls
Telegram for updates; workers only send messages."""
from __future__ import annotations

import asyncio
import logging
import signal
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.bots.handlers.admin import COMMANDS, BotContext, build_router
from app.config.brands import BrandsProvider
from app.config.settings import Settings
from app.database.database import create_engine, init_db, session_factory
from app.database.repository import Repository
from app.marketplaces.base import MarketplaceClient
from app.services.auctions import AuctionsDigest, Reminders
from app.services.currency import CurrencyService, NBGProvider
from app.services.deduplication import DeduplicationService, ImageHasher
from app.services.monitoring import MarketplaceMonitor
from app.services.notifications import Formatter, Notifier, PhotoFetcher

log = logging.getLogger(__name__)


def _token(settings: Settings) -> str:
    if not settings.bot_token or not settings.bot_token.get_secret_value():
        raise SystemExit("BOT_TOKEN is not set")
    return settings.bot_token.get_secret_value()


class Shared:
    """Objects every process needs."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.tz = ZoneInfo(settings.local_timezone)
        self.engine = create_engine(settings.async_database_url)
        self.repo = Repository(session_factory(self.engine))
        self.brands = BrandsProvider(settings.brands_file)
        self.currency = CurrencyService(self.repo, NBGProvider(), settings.currency_target_list,
                                        settings.currency_refresh_minutes)
        self.bot = Bot(_token(settings), default=DefaultBotProperties(parse_mode=ParseMode.HTML))
        self.photos = PhotoFetcher(settings.user_agent)
        self.notifier = Notifier(
            self.bot, settings.destination, self.repo, self.currency,
            Formatter(self.brands.get, self.currency, self.tz),
            settings.max_notification_attempts, settings.notify_delay_seconds, photo_fetcher=self.photos,
        )

    async def start(self) -> None:
        await init_db(self.engine)

    async def close(self) -> None:
        await self.photos.close()
        await self.bot.session.close()
        await self.engine.dispose()


async def _wait_for_signal() -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()


async def run_worker(marketplace: str, settings: Settings, client: MarketplaceClient) -> None:
    """Search one marketplace every CHECK_INTERVAL seconds and post new listings."""
    shared = Shared(settings)
    await shared.start()
    repo = shared.repo
    hasher = ImageHasher(user_agent=settings.user_agent) if settings.image_hash_enabled else None
    dedup = DeduplicationService(repo, settings.cross_dedup_enabled, settings.cross_dedup_threshold,
                                 settings.cross_dedup_window_days, hasher)
    monitor = MarketplaceMonitor(
        client, repo, shared.brands, dedup, shared.notifier,
        request_delay=settings.request_delay_seconds, retries=settings.fetch_retries,
        max_age_minutes=settings.max_listing_age_minutes,
        max_backoff_minutes=settings.max_block_backoff_minutes,
    )
    stuck = await repo.recover_stuck(marketplace)
    if stuck:
        log.warning("listings interrupted mid-send marked uncertain (not resent)", extra={"count": stuck})
    await repo.get_state(marketplace)
    if await shared.currency.latest() is None:
        await shared.currency.refresh()  # the bot process refreshes later; this covers the first start

    sched = AsyncIOScheduler(timezone="UTC")
    sched.add_job(monitor.run_cycle, "interval", seconds=settings.check_interval, id="monitor",
                  max_instances=1, coalesce=True, misfire_grace_time=settings.check_interval,
                  next_run_time=datetime.now(timezone.utc))  # first run immediately
    sched.start()
    log.info("worker started", extra={"marketplace": marketplace})
    try:
        await _wait_for_signal()
    finally:
        log.info("worker shutting down", extra={"marketplace": marketplace})
        sched.shutdown(wait=False)
        await client.close()
        if hasher:
            await hasher.close()
        await shared.close()


def build_bot_scheduler(shared: Shared, digest: AuctionsDigest | None, reminders: Reminders) -> AsyncIOScheduler:
    s = shared.settings
    sched = AsyncIOScheduler(timezone="UTC")
    sched.add_job(shared.currency.refresh, "interval", minutes=s.currency_refresh_minutes, id="currency",
                  max_instances=1, coalesce=True)
    sched.add_job(reminders.run, "interval", seconds=60, id="reminders", max_instances=1, coalesce=True,
                  next_run_time=datetime.now(timezone.utc))
    if digest is not None:
        hour, minute = s.digest_hour_minute
        sched.add_job(digest.run, "cron", hour=hour, minute=minute, timezone=shared.tz, id="digest",
                      max_instances=1, coalesce=True, misfire_grace_time=3 * 3600)
    return sched


async def run_bot(settings: Settings) -> None:
    """Commands, 🔔 buttons, exchange rates, the daily auctions list and reminders."""
    shared = Shared(settings)
    await shared.start()
    await shared.currency.refresh()

    digest = None
    yahoo = None
    if "yahoo" in settings.marketplace_list and settings.auctions_digest_enabled:
        from app.config.brands import load_brands
        from app.marketplaces.yahoo_auctions import YahooAuctionsClient

        rules = load_brands(settings.brands_file).rules("yahoo")
        yahoo = YahooAuctionsClient(settings.user_agent, settings.request_timeout_seconds,
                                    rules.category_id, settings.yahoo_sort_newest)
        digest = AuctionsDigest(yahoo, shared.repo, shared.brands, shared.currency, shared.bot,
                                lambda: settings.destination("auctions"), shared.tz,
                                settings.auctions_digest_max_pages, settings.auctions_digest_max_messages,
                                settings.request_delay_seconds, photo_fetcher=shared.photos)
    reminders = Reminders(shared.repo, shared.bot, lambda: settings.destination("auctions"),
                          settings.reminder_minutes_before, shared.tz)

    dp = Dispatcher()
    dp["ctx"] = BotContext(shared.repo, shared.brands, shared.currency, shared.notifier, digest, reminders,
                           settings.admin_ids, settings.marketplace_list, settings.check_interval,
                           settings.auctions_digest_time, shared.tz)
    dp.include_router(build_router())

    sched = build_bot_scheduler(shared, digest, reminders)
    sched.start()
    try:
        try:
            await shared.bot.set_my_commands(COMMANDS)
        except Exception:
            log.exception("could not set bot commands")
        log.info("bot started")
        await dp.start_polling(shared.bot, handle_signals=True, allowed_updates=["message", "callback_query"])
    finally:
        log.info("bot shutting down")
        sched.shutdown(wait=False)
        if yahoo:
            await yahoo.close()
        await shared.close()
