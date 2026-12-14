from datetime import timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from app.config.brands import BrandsProvider
from app.database.models import Listing, NotificationStatus as S, utcnow
from app.services.currency import CurrencyService, nbg_rates
from app.services.notifications import CAPTION_LIMIT, Formatter, listing_keyboard
from tests.conftest import BRANDS_FILE, LV, FakeBot, FakeClient, StaticRates, make_monitor, make_notifier, \
    mark_seen_before, raw

NBG_SAMPLE = [{"date": "2026-12-11T00:00:00.000Z", "currencies": [
    {"code": "JPY", "quantity": 100, "rate": 1.6063},
    {"code": "CNY", "quantity": 10, "rate": 3.6200},
    {"code": "USD", "quantity": 1, "rate": 2.5880},
]}]
TZ = ZoneInfo("Asia/Tbilisi")


def sample(**kw):
    base = dict(id=1, marketplace="mercari", external_listing_id="m1", canonical_url="https://jp.mercari.com/item/m1",
                brand="louis_vuitton", product="bags", model=None, title="ルイヴィトン ショルダーバッグ",
                price=45000, currency="JPY", buy_now=None, is_auction=False, image_url=None, condition="Used",
                published_at=utcnow(), ends_at=None, bid_count=None)
    base.update(kw)
    return Listing(**base)


def fmt(repo=None):
    currency = CurrencyService(repo, None, ["USD", "GEL"], 45)
    return Formatter(BrandsProvider(BRANDS_FILE).get, currency, TZ), currency


def test_nbg_rates_and_conversion():
    rs = nbg_rates(NBG_SAMPLE)
    _, cur = fmt()
    assert rs.gel_per["JPY"] == Decimal("0.016063")
    conv = cur.convert(45000, "JPY", rs)
    assert conv["GEL"] == Decimal("722.84")
    assert conv["USD"] == Decimal("279.30")  # 45000 * 0.016063 / 2.588
    yuan = cur.convert(1000, "CNY", rs)
    assert yuan["GEL"] == Decimal("362.00") and yuan["USD"] == Decimal("139.88")


def test_message_format():
    rates = nbg_rates(NBG_SAMPLE)
    f, _ = fmt()
    text = f.listing(sample(), rates)
    for part in ["🟢 <b>MERCARI JAPAN</b>", "👜 <b>NEW BAGS FOUND</b>", "Brand:</b> LOUIS VUITTON", "¥45,000 JPY",
                 "USD:</b> ~$279.30", "GEL:</b> ~₾722.84", "approximate", "Condition:</b> Used",
                 "ルイヴィトン ショルダーバッグ", "#LouisVuitton #Bags #Mercari"]:
        assert part in text, part
    s = f.listing(sample(product="sunglasses", brand="hermes"), rates)
    assert "🕶 <b>NEW SUNGLASSES FOUND</b>" in s and "#Hermes #Sunglasses" in s


def test_yahoo_auction_shows_end_time_in_tbilisi():
    rates = nbg_rates(NBG_SAMPLE)
    f, _ = fmt()
    ends = utcnow().replace(hour=10, minute=0, second=0, microsecond=0) + timedelta(days=1)
    y = f.listing(sample(marketplace="yahoo", is_auction=True, ends_at=ends, bid_count=7), rates)
    assert "🔵 <b>YAHOO AUCTIONS JAPAN</b>" in y and "Current bid" in y
    assert "Auction ends:</b>" in y and "14:00 (Tbilisi) · 7 bids" in y  # UTC+4
    kb = listing_keyboard(sample(marketplace="yahoo", is_auction=True, ends_at=ends))
    assert kb.inline_keyboard[1][0].callback_data == "rem:1"
    assert len(listing_keyboard(sample()).inline_keyboard) == 1  # no 🔔 without an auction


def test_message_without_rates_never_invents_numbers():
    f, _ = fmt()
    text = f.listing(sample(), None)
    assert "¥45,000 JPY" in text and "temporarily unavailable" in text and "USD" not in text


def test_long_titles_fit_photo_caption():
    f, _ = fmt()
    assert len(f.listing(sample(title="ルイヴィトン " * 400), None)) <= CAPTION_LIMIT


def test_html_is_escaped():
    f, _ = fmt()
    assert "&lt;b&gt;" in f.listing(sample(title="<b>x</b> バッグ"), None)


async def test_rates_cached_and_used_when_provider_down(repo):
    ok = CurrencyService(repo, StaticRates(), ["USD", "GEL"], 45)
    assert (await ok.refresh(force=True)).gel_per["USD"] == Decimal("2.6")
    down = CurrencyService(repo, StaticRates(fail=True), ["USD", "GEL"], 45)
    rs = await down.refresh(force=True)
    assert rs is not None and rs.gel_per["JPY"] == Decimal("0.016") and rs.gel_per["CNY"] == Decimal("0.38")


async def test_no_cache_and_provider_down_gives_none(repo):
    assert await CurrencyService(repo, StaticRates(fail=True), ["USD"], 45).refresh(force=True) is None


async def test_failed_notification_is_retried_then_marked_sent(repo):
    client = FakeClient("mercari", {LV: [raw(ext="m1")]})
    bot = FakeBot(fail_times=1)
    await mark_seen_before(repo, "mercari")
    mon = make_monitor(repo, client, bot)
    r1 = await mon.run_cycle()
    assert r1.sent == 0
    [row] = await repo.listings_to_notify("mercari", 5)
    assert row.notification_status == S.FAILED and row.notify_attempts == 1
    r2 = await mon.run_cycle()
    assert r2.sent == 1 and len(bot.sent) == 1
    assert await repo.listings_to_notify("mercari", 5) == []


async def test_gives_up_after_max_attempts(repo):
    client = FakeClient("mercari", {LV: [raw(ext="m1")]})
    await mark_seen_before(repo, "mercari")
    mon = make_monitor(repo, client, FakeBot(fail_times=99), max_attempts=2)
    for _ in range(4):
        await mon.run_cycle()
    assert (await repo.stats("mercari")).get(S.GAVE_UP) == 1


async def test_photo_rejected_falls_back_to_text(repo):
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import SendPhoto

    class PhotoFailBot(FakeBot):
        async def send_photo(self, chat_id, photo, caption, reply_markup=None, **kw):
            raise TelegramBadRequest(SendPhoto(chat_id=chat_id, photo=photo), "wrong file identifier/HTTP URL")

    client = FakeClient("mercari", {LV: [raw(ext="m1", image="https://x/1.jpg")]})
    bot = PhotoFailBot()
    await mark_seen_before(repo, "mercari")
    await make_monitor(repo, client, bot).run_cycle()
    assert [m["kind"] for m in bot.sent] == ["text"]
    assert bot.sent[0]["topic"] == 2


async def test_interrupted_send_is_not_resent(repo):
    client = FakeClient("mercari", {LV: [raw(ext="m1")]})
    await mark_seen_before(repo, "mercari")
    await make_monitor(repo, client, FakeBot(fail_times=99)).run_cycle()
    [row] = await repo.listings_to_notify("mercari", 5)
    assert await repo.claim(row.id)             # simulate crash right after claiming
    assert await repo.recover_stuck("mercari") == 1
    bot = FakeBot()
    await make_monitor(repo, client, bot).run_cycle()
    assert bot.sent == []


async def test_latest_with_image_for_test_command(repo):
    await mark_seen_before(repo, "mercari")
    client = FakeClient("mercari", {LV: [raw(ext="m1"), raw(ext="m2", image="https://x/2.jpg", minutes_ago=1)]})
    await make_monitor(repo, client, FakeBot()).run_cycle()
    assert (await repo.latest_with_image(product="bags")).external_listing_id == "m2"
    assert await repo.latest_with_image(product="sunglasses") is None


async def test_photo_is_downloaded_and_uploaded_as_file(repo):
    from aiogram.types import BufferedInputFile

    async def fetch(url):
        return b"\xff\xd8jpegbytes"

    bot = FakeBot()
    await make_notifier(repo, bot, photo_fetcher=fetch).send(sample(image_url="https://img.test/1.jpg"), None)
    assert bot.sent[0]["kind"] == "photo" and isinstance(bot.sent[0]["photo"], BufferedInputFile)


async def test_photo_download_failure_falls_back_to_url(repo):
    async def fetch(url):
        return None

    bot = FakeBot()
    await make_notifier(repo, bot, photo_fetcher=fetch).send(sample(image_url="https://img.test/1.jpg"), None)
    assert bot.sent[0]["photo"] == "https://img.test/1.jpg"
