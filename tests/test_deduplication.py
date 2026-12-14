from app.database.database import create_engine, init_db, session_factory
from app.database.models import Listing, NotificationStatus as S
from app.database.repository import Repository
from app.services.deduplication import dhash_bytes, hamming, score_pair
from tests.conftest import LV, LV_BAG, FakeBot, FakeClient, make_monitor, mark_seen_before, raw


async def test_same_listing_from_multiple_keywords_sent_once(repo):
    item = raw(ext="m1", title="LOUIS VUITTON ルイヴィトン ショルダーバッグ")
    client = FakeClient("mercari", {LV: [item], "シャネル": [item]})
    bot = FakeBot()
    await mark_seen_before(repo, "mercari")
    report = await make_monitor(repo, client, bot).run_cycle()
    assert report.new == 1 and report.sent == 1
    assert len(bot.sent) == 1


async def test_consecutive_cycles_do_not_resend(repo):
    client = FakeClient("mercari", {LV: [raw(ext="m1")]})
    bot = FakeBot()
    await mark_seen_before(repo, "mercari")
    mon = make_monitor(repo, client, bot)
    await mon.run_cycle()
    await mon.run_cycle()
    await mon.run_cycle()
    assert len(bot.sent) == 1


async def test_database_unique_constraint(repo):
    data = dict(marketplace="yahoo", external_listing_id="a1", canonical_url="u1", brand="chanel",
                title="t", content_hash="h", notification_status=S.PENDING, notify_attempts=0)
    assert await repo.insert_listing(dict(data)) is not None
    assert await repo.insert_listing(dict(data)) is None


async def test_persistence_after_restart(tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path / 'p.db'}"
    client = FakeClient("yahoo", {LV_BAG: [raw("yahoo", "y1")]})

    for run in range(2):  # two "process lifetimes" on the same file
        engine = create_engine(url)
        await init_db(engine)
        repo = Repository(session_factory(engine))
        if run == 0:
            await mark_seen_before(repo, "yahoo")
        bot = FakeBot()
        await make_monitor(repo, client, bot).run_cycle()
        assert len(bot.sent) == (1 if run == 0 else 0)
        await engine.dispose()


def _listing(mp, title, price, image_hash=None, brand="louis_vuitton", id_=1, product="bags", currency="JPY"):
    return Listing(id=id_, marketplace=mp, external_listing_id=str(id_), canonical_url=f"u{id_}", brand=brand,
                   title=title, price=price, image_hash=image_hash, content_hash="", product=product,
                   currency=currency)


def test_cross_market_same_bag_scores_high(brands_config):
    b = brands_config.brands["louis_vuitton"]
    a = _listing("mercari", "ルイヴィトン ナイル M45244 モノグラム ショルダーバッグ", 98000, "f0f0f0f0f0f0f0f0")
    c = _listing("yahoo", "LOUIS VUITTON ナイル M45244 モノグラム", 99000, "f0f0f0f0f0f0f0f1", id_=2)
    assert score_pair(a, c, b).score >= 0.8


def test_different_models_are_never_merged(brands_config):
    b = brands_config.brands["louis_vuitton"]
    a = _listing("mercari", "ルイヴィトン M45244 ショルダーバッグ", 98000, "f0f0f0f0f0f0f0f0")
    c = _listing("yahoo", "ルイヴィトン M40780 ショルダーバッグ", 98000, "f0f0f0f0f0f0f0f0", id_=2)
    assert score_pair(a, c, b).score < 0.8


def test_different_products_are_never_merged(brands_config):
    b = brands_config.brands["chanel"]
    a = _listing("mercari", "シャネル ココマーク", 30000, "f0f0f0f0f0f0f0f0", brand="chanel")
    c = _listing("yahoo", "シャネル ココマーク", 30000, "f0f0f0f0f0f0f0f0", brand="chanel", id_=2,
                 product="sunglasses")
    assert score_pair(a, c, b).score == 0


def test_prices_in_other_currencies_are_not_compared(brands_config):
    b = brands_config.brands["gucci"]
    a = _listing("mercari", "グッチ ジャッキー ハンドバッグ", 5000, brand="gucci")
    c = _listing("xianyu", "グッチ ジャッキー ハンドバッグ", 5000, brand="gucci", id_=2, currency="CNY")
    assert "price ±5%" not in score_pair(a, c, b).reasons


def test_similar_title_and_price_alone_is_not_enough(brands_config):
    b = brands_config.brands["gucci"]
    a = _listing("mercari", "グッチ GGキャンバス トートバッグ", 12000, brand="gucci")
    c = _listing("yahoo", "グッチ GGキャンバス トートバッグ", 12000, brand="gucci", id_=2)
    assert score_pair(a, c, b).score < 0.8  # when unsure, keep both


async def test_cross_market_duplicate_not_sent_twice(repo):
    t = "LOUIS VUITTON ルイヴィトン ナイル M45244 ショルダーバッグ"
    merc = FakeClient("mercari", {LV: [raw("mercari", "m9", t, 58000)]})
    yah = FakeClient("yahoo", {LV_BAG: [raw("yahoo", "y9", t, 59000)]})
    bot_m, bot_y = FakeBot(), FakeBot()
    await mark_seen_before(repo, "mercari")
    await mark_seen_before(repo, "yahoo")
    await make_monitor(repo, merc, bot_m).run_cycle()
    report = await make_monitor(repo, yah, bot_y).run_cycle()
    assert len(bot_m.sent) == 1 and len(bot_y.sent) == 0 and report.duplicates == 1


async def test_cross_market_dedup_can_be_disabled(repo):
    t = "LOUIS VUITTON ルイヴィトン ナイル M45244 ショルダーバッグ"
    merc = FakeClient("mercari", {LV: [raw("mercari", "m9", t, 58000)]})
    yah = FakeClient("yahoo", {LV_BAG: [raw("yahoo", "y9", t, 58000)]})
    bot_m, bot_y = FakeBot(), FakeBot()
    await mark_seen_before(repo, "mercari")
    await mark_seen_before(repo, "yahoo")
    await make_monitor(repo, merc, bot_m, dedup_enabled=False).run_cycle()
    await make_monitor(repo, yah, bot_y, dedup_enabled=False).run_cycle()
    assert len(bot_m.sent) == 1 and len(bot_y.sent) == 1


def test_image_hash():
    from io import BytesIO
    from PIL import Image, ImageEnhance

    def photo(seed):
        img = Image.new("L", (120, 100))
        img.putdata([((x * seed + y * 7) ^ (x * y)) % 256 for y in range(100) for x in range(120)])
        return img

    def to_bytes(img):
        buf = BytesIO(); img.convert("RGB").save(buf, "JPEG", quality=80); return buf.getvalue()

    original = photo(3)
    same_resized = ImageEnhance.Brightness(original.resize((300, 250))).enhance(1.1)
    other = photo(11)
    h1, h2, h3 = (dhash_bytes(to_bytes(i)) for i in (original, same_resized, other))
    assert hamming(h1, h2) <= 6
    assert hamming(h1, h3) > 6
    assert dhash_bytes(b"not an image") is None
