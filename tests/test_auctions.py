from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app.config.brands import BrandsProvider
from app.database.models import NotificationStatus as S, utcnow
from app.marketplaces.yahoo_auctions import PAGE_SIZE
from app.services.auctions import AuctionsDigest, Reminders, tomorrow_window
from app.services.currency import CurrencyService
from tests.conftest import BRANDS_FILE, LV_BAG, FakeBot, StaticRates, raw, routes

TZ = ZoneInfo("Asia/Tbilisi")


class FakeYahoo:
    """search_ending returns pages from a list, ending-soonest first."""

    def __init__(self, items_by_keyword):
        self.items = items_by_keyword
        self.calls = []

    async def search_ending(self, keyword, offset=1):
        self.calls.append((keyword, offset))
        items = sorted(self.items.get(keyword, []), key=lambda r: r.ends_at)
        return items[offset - 1: offset - 1 + PAGE_SIZE]


def ends_tomorrow_at(hour_local):
    day, start, _ = tomorrow_window(utcnow(), TZ)
    return start + timedelta(hours=hour_local)


def auction(ext, title="ルイヴィトン ナイル ショルダーバッグ", hour=15, **kw):
    r = raw("yahoo", ext, title, auction=True, **kw)
    r.ends_at = ends_tomorrow_at(hour)
    r.bid_count = 3
    return r


async def make_digest(repo, yahoo, bot, max_messages=15, photo_fetcher=None):
    currency = CurrencyService(repo, StaticRates(), ["USD", "GEL"], 45)
    await currency.refresh(force=True)
    return AuctionsDigest(yahoo, repo, BrandsProvider(BRANDS_FILE), currency, bot, lambda: routes("auctions"),
                          TZ, max_pages=10, max_messages=max_messages, request_delay=0,
                          photo_fetcher=photo_fetcher)


def test_tomorrow_window_is_local_midnight_to_midnight():
    now = datetime(2026, 12, 14, 18, 0)  # 22:00 in Tbilisi
    day, start, end = tomorrow_window(now, TZ)
    assert day.isoformat() == "2026-12-15"
    assert start == datetime(2026, 12, 14, 20, 0) and end == datetime(2026, 12, 15, 20, 0)  # UTC


async def test_digest_keeps_only_tomorrows_auctions_of_monitored_items(repo):
    today = auction("y0")
    today.ends_at = utcnow() + timedelta(minutes=30)
    later = auction("y9")
    later.ends_at = ends_tomorrow_at(30)  # the day after tomorrow
    fixed = auction("y5")
    fixed.is_auction = False
    items = [today, auction("y1", hour=9), auction("y2", hour=20), later, fixed,
             auction("y3", title="ルイヴィトン 長財布")]  # wallet: dropped by the filter
    digest = await make_digest(repo, FakeYahoo({LV_BAG: items}), FakeBot())
    result = await digest.collect()
    assert [l.external_listing_id for l in result.items] == ["y1", "y2"]
    assert all(l.notification_status == S.DIGEST for l in result.items)


async def test_digest_pages_until_past_tomorrow(repo):
    items = [auction(f"y{i}", hour=1 + i * 20 / 250) for i in range(250)]
    yahoo = FakeYahoo({LV_BAG: items})
    digest = await make_digest(repo, yahoo, FakeBot())
    result = await digest.collect()
    assert len(result.items) == 250
    assert [o for k, o in yahoo.calls if k == LV_BAG] == [1, 101, 201]


async def test_digest_messages_csv_and_buttons(repo):
    items = [auction(f"y{i}") for i in range(25)] + [auction("s1", title="ルイヴィトン サングラス Z1234")]
    bot = FakeBot()
    digest = await make_digest(repo, FakeYahoo({LV_BAG: items}), bot)
    result = await digest.run(force=True)
    assert len(result.items) == 26
    kinds = [m["kind"] for m in bot.sent]
    # no photos available -> plain text: summary, bags 1-10, 11-20, 21-25, sunglasses, CSV
    assert kinds == ["text", "text", "text", "text", "text", "document"]
    assert all(m["topic"] == 4 for m in bot.sent)
    summary, bags1 = bot.sent[0]["text"], bot.sent[1]["text"]
    assert "ENDING TOMORROW" in summary and "👜 Bags: <b>25</b>" in summary and "🕶 Sunglasses: <b>1</b>" in summary
    assert "Bags · Louis Vuitton</b> 1–10 of 25" in bags1 and "≈₾720" in bags1
    buttons = [b for row in bot.sent[1]["reply_markup"].inline_keyboard for b in row]
    assert len(buttons) == 10 and buttons[0].callback_data.startswith("rem:")
    csv_text = bot.sent[-1]["document"].data.decode("utf-8-sig")
    assert csv_text.count("\n") == 27 and "ends (Tbilisi)" in csv_text


async def test_message_cap_points_to_the_csv(repo):
    items = [auction(f"y{i}") for i in range(60)]
    bot = FakeBot()
    digest = await make_digest(repo, FakeYahoo({LV_BAG: items}), bot, max_messages=1)
    await digest.run(force=True)
    assert "show 10; all 60 are in the CSV" in bot.sent[0]["text"]
    assert [m["kind"] for m in bot.sent] == ["text", "text", "document"]


async def test_digest_is_sent_once_per_day(repo):
    bot = FakeBot()
    digest = await make_digest(repo, FakeYahoo({LV_BAG: [auction("y1")]}), bot)
    assert await digest.run() is not None
    assert await digest.run() is None  # e.g. after a restart the same evening
    assert sum(1 for m in bot.sent if m["kind"] == "document") == 1


async def test_reminder_is_posted_once_before_the_end(repo):
    row = await repo.get_or_insert({
        "marketplace": "yahoo", "external_listing_id": "y1", "canonical_url": "https://a/y1", "brand": "chanel",
        "product": "bags", "title": "シャネル マトラッセ", "is_auction": True,
        "ends_at": utcnow() + timedelta(minutes=50), "notification_status": S.DIGEST, "notify_attempts": 0,
        "content_hash": "h",
    })
    bot = FakeBot()
    rem = Reminders(repo, bot, lambda: routes("auctions"), 60, TZ)
    assert await repo.add_reminder(row.id, 42, "Nika", rem.remind_at(row.ends_at))
    assert not await repo.add_reminder(row.id, 42, "Nika", rem.remind_at(row.ends_at))  # pressed twice
    assert await rem.run() == 1
    assert await rem.run() == 0
    assert "tg://user?id=42" in bot.sent[0]["text"] and "ends in <b>4" in bot.sent[0]["text"]
    assert bot.sent[0]["topic"] == 4


async def test_reminder_for_an_ended_auction_is_dropped(repo):
    row = await repo.get_or_insert({
        "marketplace": "yahoo", "external_listing_id": "y2", "canonical_url": "https://a/y2", "brand": "gucci",
        "product": "bags", "title": "グッチ", "is_auction": True, "ends_at": utcnow() - timedelta(minutes=1),
        "notification_status": S.DIGEST, "notify_attempts": 0, "content_hash": "h",
    })
    bot = FakeBot()
    rem = Reminders(repo, bot, lambda: routes("auctions"), 60, TZ)
    await repo.add_reminder(row.id, 1, "A", utcnow() - timedelta(minutes=5))
    assert await rem.run() == 0 and bot.sent == []
    assert await repo.due_reminders(utcnow()) == []


async def test_bot_scheduler_jobs(repo, monkeypatch):
    from app.bots import factory
    from app.config.settings import Settings

    class S2:
        settings = Settings(bot_token="1:x", auctions_digest_time="21:30", _env_file=None)
        tz = TZ
        currency = CurrencyService(repo, StaticRates(), ["USD"], 45)

    rem = Reminders(repo, FakeBot(), lambda: routes("auctions"), 60, TZ)
    sched = factory.build_bot_scheduler(S2, rem, rem)  # anything with .run
    trig = sched.get_job("digest").trigger
    assert str(trig) == "cron[hour='21', minute='30']" and str(trig.timezone) == "Asia/Tbilisi"
    assert sched.get_job("reminders").trigger.interval.total_seconds() == 60
    assert sched.get_job("currency").trigger.interval.total_seconds() == 45 * 60


def test_destinations():
    from app.config.settings import Settings
    s = Settings(telegram_chat_id="-1001", chat_bags="-1001:5", chat_auctions="-1002", _env_file=None)
    assert s.destination("bags") == ("-1001", 5)
    assert s.destination("sunglasses") == ("-1001", None)  # falls back to TELEGRAM_CHAT_ID
    assert s.destination("auctions") == ("-1002", None)


async def test_digest_sends_numbered_photo_collages(repo):
    from io import BytesIO
    from PIL import Image

    buf = BytesIO(); Image.new("RGB", (400, 300), "red").save(buf, "JPEG"); jpeg = buf.getvalue()

    async def fetch(url):
        return None if url.endswith("y3.jpg") else jpeg  # one photo fails -> grey tile

    items = [auction(f"y{i}", image=f"https://img.test/y{i}.jpg") for i in range(12)]
    bot = FakeBot()
    digest = await make_digest(repo, FakeYahoo({LV_BAG: items}), bot, photo_fetcher=fetch)
    await digest.run(force=True)
    assert [m["kind"] for m in bot.sent] == ["text", "photo", "photo", "document"]
    first = bot.sent[1]
    img = Image.open(BytesIO(first["photo"].data))
    assert img.size == (5 * 300 + 4 * 6, 2 * 300 + 6)  # 10 tiles, 5 x 2
    assert first["text"].startswith("👜 <b>Bags · Louis Vuitton</b> 1–10 of 12")
    assert len([b for row in first["reply_markup"].inline_keyboard for b in row]) == 10


def test_caption_fits_telegram_limit():
    from app.services.auctions import _visible_len
    assert _visible_len('<b>1.</b> <a href="https://x">a&amp;b</a>') == len("1. a&b")
