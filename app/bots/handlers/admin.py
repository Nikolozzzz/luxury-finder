"""Telegram commands and buttons of the single Luxury Finder bot.

Everything except /start, /help, /where and the 🔔 button is admin-only."""
from __future__ import annotations

import asyncio
import html
from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.filters import BaseFilter, Command, CommandObject, CommandStart
from aiogram.types import BotCommand, CallbackQuery, Message

from app.config.brands import BrandsProvider
from app.database.models import Listing, utcnow
from app.database.repository import Repository
from app.marketplaces.base import MARKETPLACE_LABELS
from app.services.auctions import AuctionsDigest, Reminders
from app.services.currency import CurrencyService
from app.services.notifications import Notifier, _jst, local_time

MARKET_URLS = {
    "mercari": "https://jp.mercari.com/",
    "yahoo": "https://auctions.yahoo.co.jp/",
    "xianyu": "https://www.goofish.com/",
}


@dataclass
class BotContext:
    repo: Repository
    brands: BrandsProvider
    currency: CurrencyService
    notifier: Notifier
    digest: AuctionsDigest | None
    reminders: Reminders
    admin_ids: set[int]
    marketplaces: list[str]
    check_interval: int
    digest_time: str
    tz: ZoneInfo


COMMANDS = [
    BotCommand(command="start", description="About this bot"),
    BotCommand(command="help", description="List commands"),
    BotCommand(command="status", description="Status of every marketplace"),
    BotCommand(command="brands", description="Monitored brands and products"),
    BotCommand(command="sources", description="Marketplaces and how they are read"),
    BotCommand(command="pause", description="Pause all, or one: /pause yahoo"),
    BotCommand(command="resume", description="Resume all, or one: /resume yahoo"),
    BotCommand(command="test", description="Send a test message to each topic"),
    BotCommand(command="digest", description="Send tomorrow's auctions list now"),
    BotCommand(command="where", description="Show this chat's and topic's ID"),
]


class IsAdmin(BaseFilter):
    async def __call__(self, message: Message, ctx: BotContext) -> bool:
        uid = message.from_user.id if message.from_user else None
        if uid in ctx.admin_ids:
            return True
        await message.answer("⛔ Not authorized.")
        return False


def _ago(dt: datetime | None) -> str:
    if dt is None:
        return "never"
    secs = int((utcnow() - dt).total_seconds())
    if secs < 90:
        return f"{secs}s ago"
    if secs < 5400:
        return f"{secs // 60} min ago"
    return f"{secs // 3600} h ago"


def _targets(ctx: BotContext, arg: str | None) -> list[str] | None:
    """Marketplaces named in /pause or /resume (none = all). None = unknown name."""
    if not arg:
        return list(ctx.marketplaces)
    name = arg.strip().lower()
    return [name] if name in ctx.marketplaces else None


def build_router() -> Router:
    router = Router()

    @router.message(CommandStart())
    async def start(message: Message, ctx: BotContext) -> None:
        cfg = ctx.brands.get()
        brands = ", ".join(b.display_name for b in cfg.enabled_brands)
        products = ", ".join(f"{p.emoji} {p.display_name}" for p in cfg.enabled_products)
        markets = ", ".join(f"{MARKETPLACE_LABELS[m][0]} {MARKETPLACE_LABELS[m][1].title()}"
                            for m in ctx.marketplaces if m in MARKETPLACE_LABELS)
        await message.answer(
            "👜 <b>Luxury Finder</b>\n\n"
            f"I watch {markets} for new {products} of {html.escape(brands)} and post each new listing "
            f"once. Every evening at {ctx.digest_time} (Tbilisi) I post the Yahoo auctions that end "
            "the next day.\n\n"
            f"Your Telegram ID: <code>{message.from_user.id}</code>\nSend /help for commands."
        )

    @router.message(Command("help"))
    async def help_(message: Message) -> None:
        await message.answer("\n".join(f"/{c.command} – {c.description}" for c in COMMANDS)
                             + "\n\n<i>Admin commands work only for authorized user IDs.</i>")

    @router.message(Command("where"))
    async def where(message: Message) -> None:
        topic = message.message_thread_id if message.is_topic_message else None
        value = f"{message.chat.id}:{topic}" if topic else f"{message.chat.id}"
        await message.answer(f"📍 Chat: <code>{message.chat.id}</code>\n"
                             f"Topic: <code>{topic if topic else '— (main chat)'}</code>\n\n"
                             f"Value for the setting: <code>{value}</code>")

    @router.message(Command("status"), IsAdmin())
    async def status(message: Message, ctx: BotContext) -> None:
        lines = ["📊 <b>Status</b>"]
        states = {st.marketplace: st for st in await ctx.repo.all_states()}
        for m in ctx.marketplaces:
            emoji, label = MARKETPLACE_LABELS.get(m, ("⚪", m))
            st = states.get(m)
            if st is None:
                lines += ["", f"{emoji} <b>{label}</b>: not started yet"]
                continue
            stats = await ctx.repo.stats(m)
            state = "⏸ paused" if st.paused else st.status
            lines += [
                "", f"{emoji} <b>{label}</b>: {html.escape(state)}",
                f"Last scan: {_ago(st.last_scan_at)} · last OK: {_ago(st.last_successful_scan_at)}",
                f"Sent 24h: {stats.get('sent_24h', 0)} · total sent: {stats.get('sent', 0)} · "
                f"queued: {stats.get('pending', 0) + stats.get('failed', 0)} · "
                f"cross-dupes: {stats.get('duplicate', 0)}",
            ]
            if st.backoff_until and st.backoff_until > utcnow():
                lines.append(f"Backing off until {_jst(st.backoff_until)}")
            if st.error_message:
                lines.append(f"⚠️ {html.escape(st.error_message[:300])}")
        if "yahoo" in ctx.marketplaces:
            lines += ["", f"⏰ Tomorrow's auctions list: daily at {ctx.digest_time} (Tbilisi)"]
        rates = await ctx.currency.latest()
        if rates:
            r = ", ".join(f"1 {c} = {rates.rate(c, 'GEL'):.4f} GEL" for c in ("JPY", "CNY", "USD")
                          if rates.rate(c, "GEL") is not None)
            lines += ["", f"💱 {r}", f"({html.escape(rates.source)}, {rates.rate_date}, updated {_ago(rates.fetched_at)})"]
        else:
            lines += ["", "💱 No exchange rates cached yet"]
        await message.answer("\n".join(lines))

    @router.message(Command("brands"), IsAdmin())
    async def brands(message: Message, ctx: BotContext) -> None:
        cfg = ctx.brands.get()
        lines = ["🏷 <b>Brands</b>"]
        for b in cfg.brands.values():
            mark = "✅" if b.enabled else "⛔"
            kws = ", ".join(b.search_keywords + b.japanese_keywords)
            lines.append(f"{mark} <b>{html.escape(b.display_name)}</b> – {html.escape(kws)}")
        lines.append("\n🛍 <b>Products</b>")
        for p in cfg.products.values():
            lines.append(f"{'✅' if p.enabled else '⛔'} {p.emoji} {html.escape(p.display_name)}")
        lines.append("")
        for m in ctx.marketplaces:
            lines.append(f"{MARKETPLACE_LABELS.get(m, ('⚪', m))[0]} {len(cfg.search_terms(m))} searches per cycle")
        await message.answer("\n".join(lines))

    @router.message(Command("sources"), IsAdmin())
    async def sources(message: Message, ctx: BotContext) -> None:
        lines = []
        for m in ctx.marketplaces:
            emoji, label = MARKETPLACE_LABELS.get(m, ("⚪", m))
            lines.append(f"{emoji} <b>{label}</b> – {MARKET_URLS.get(m, '')}")
        lines += ["", f"Interval: {ctx.check_interval}s. Blocks are never bypassed, the bot backs off instead.",
                  "💱 Rates: National Bank of Georgia"]
        await message.answer("\n".join(lines))

    @router.message(Command("pause"), IsAdmin())
    async def pause(message: Message, command: CommandObject, ctx: BotContext) -> None:
        targets = _targets(ctx, command.args)
        if targets is None:
            await message.answer(f"Unknown marketplace. Use one of: {', '.join(ctx.marketplaces)}")
            return
        for m in targets:
            await ctx.repo.update_state(m, paused=True)
        await message.answer("⏸ Paused: " + ", ".join(MARKETPLACE_LABELS.get(m, ("", m))[1] for m in targets))

    @router.message(Command("resume"), IsAdmin())
    async def resume(message: Message, command: CommandObject, ctx: BotContext) -> None:
        targets = _targets(ctx, command.args)
        if targets is None:
            await message.answer(f"Unknown marketplace. Use one of: {', '.join(ctx.marketplaces)}")
            return
        for m in targets:
            await ctx.repo.update_state(m, paused=False, backoff_until=None)
        await message.answer("▶️ Resumed: " + ", ".join(MARKETPLACE_LABELS.get(m, ("", m))[1] for m in targets))

    @router.message(Command("test"), IsAdmin())
    async def test(message: Message, ctx: BotContext) -> None:
        cfg = ctx.brands.get()
        rates = await ctx.currency.latest()
        done, failed = [], []
        for p in cfg.enabled_products:
            sample = await ctx.repo.latest_with_image(product=p.key) or Listing(
                id=0, marketplace=ctx.marketplaces[0] if ctx.marketplaces else "mercari",
                external_listing_id="test", brand=next(iter(cfg.brands), "brand"), product=p.key,
                canonical_url="https://jp.mercari.com/", model=None, title=f"{p.display_name} (sample)",
                price=45000, currency="JPY", buy_now=None, is_auction=False, image_url=None,
                condition="Used", published_at=datetime.now(timezone.utc).replace(tzinfo=None),
            )
            try:
                await ctx.notifier.send(sample, rates, test=True)
                done.append(f"{p.emoji} {p.display_name}")
            except Exception as e:
                failed.append(f"{p.emoji} {p.display_name}: {html.escape(str(e)[:150])}")
        text = ("✅ Test sent: " + ", ".join(done)) if done else ""
        if failed:
            text += "\n❌ Failed:\n" + "\n".join(failed)
        await message.answer(text or "No products enabled.")

    @router.message(Command("digest"), IsAdmin())
    async def digest(message: Message, ctx: BotContext) -> None:
        if ctx.digest is None:
            await message.answer("Yahoo is not enabled, so there is no auctions list.")
            return
        await message.answer("⏳ Collecting tomorrow's Yahoo auctions… this takes a few minutes.")
        asyncio.create_task(ctx.digest.run(force=True))

    @router.callback_query(F.data.startswith("rem:"))
    async def remind(call: CallbackQuery, ctx: BotContext) -> None:
        try:
            listing_id = int(call.data.split(":", 1)[1])
        except ValueError:
            await call.answer()
            return
        listing = await ctx.repo.get_listing(listing_id)
        now = utcnow()
        if listing is None or not listing.ends_at:
            await call.answer("This auction is no longer known.", show_alert=True)
            return
        if listing.ends_at <= now:
            await call.answer("This auction has already ended.", show_alert=True)
            return
        user = call.from_user
        name = user.full_name or user.username or str(user.id)
        remind_at = max(ctx.reminders.remind_at(listing.ends_at), now)
        added = await ctx.repo.add_reminder(listing.id, user.id, name, remind_at)
        ends = local_time(listing.ends_at, ctx.tz, "%d %b %H:%M")
        if added:
            await call.answer(f"🔔 OK! I'll remind you {ctx.reminders.minutes_before} min before it ends "
                              f"({ends} Tbilisi).\n\n{listing.title[:80]}", show_alert=True)
        else:
            await call.answer(f"You already have a reminder for this auction ({ends}).", show_alert=True)

    return router
