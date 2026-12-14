import asyncio

from app.database.models import NotificationStatus as S
from app.marketplaces.base import MarketplaceBlocked, MarketplaceError
from tests.conftest import LV, LV_BAG, FakeBot, FakeClient, make_monitor, mark_seen_before, raw


async def test_first_run_seeds_without_sending(repo):
    client = FakeClient("mercari", {LV: [raw(ext="m1"), raw(ext="m2")]})
    bot = FakeBot()
    mon = make_monitor(repo, client, bot)
    await mon.run_cycle()
    assert bot.sent == []  # existing stock is remembered, not announced
    client.results[LV].append(raw(ext="m3"))
    await mon.run_cycle()
    assert len(bot.sent) == 1


async def test_old_listings_are_not_announced(repo):
    client = FakeClient("yahoo", {LV_BAG: [raw("yahoo", "y1", minutes_ago=600), raw("yahoo", "y2", minutes_ago=3)]})
    bot = FakeBot()
    await mark_seen_before(repo, "yahoo")
    await make_monitor(repo, client, bot).run_cycle()
    assert len(bot.sent) == 1
    assert (await repo.stats("yahoo")).get(S.STALE) == 1


async def test_one_marketplace_failing_does_not_stop_the_other(repo):
    broken = FakeClient("mercari", error=MarketplaceError("site down"))
    healthy = FakeClient("yahoo", {LV_BAG: [raw("yahoo", "y1")]})
    bot_m, bot_y = FakeBot(), FakeBot()
    await mark_seen_before(repo, "mercari")
    await mark_seen_before(repo, "yahoo")
    rm, ry = await asyncio.gather(make_monitor(repo, broken, bot_m).run_cycle(),
                                  make_monitor(repo, healthy, bot_y).run_cycle())
    assert rm.errors and ry.sent == 1
    assert (await repo.get_state("mercari")).status == "error"
    assert (await repo.get_state("yahoo")).status == "ok"


async def test_unexpected_crash_is_contained(repo):
    client = FakeClient("mercari", error=ZeroDivisionError())  # not a MarketplaceError
    mon = make_monitor(repo, client, FakeBot())
    report = await mon.run_cycle()
    assert report.errors  # recorded, not raised


async def test_block_triggers_backoff_without_retry(repo):
    client = FakeClient("mercari", error=MarketplaceBlocked("HTTP 429"))
    await mark_seen_before(repo, "mercari")
    mon = make_monitor(repo, client, FakeBot())
    await mon.run_cycle()
    assert len(client.calls) == 1  # stops at the first refusal
    st = await repo.get_state("mercari")
    assert st.status == "blocked" and st.backoff_until is not None
    report = await mon.run_cycle()
    assert report.skipped and report.skipped.startswith("backing off") and len(client.calls) == 1


async def test_pause_and_resume(repo):
    client = FakeClient("mercari", {LV: [raw(ext="m1")]})
    bot = FakeBot()
    await mark_seen_before(repo, "mercari")
    await repo.update_state("mercari", paused=True)
    mon = make_monitor(repo, client, bot)
    assert (await mon.run_cycle()).skipped == "paused" and client.calls == []
    await repo.update_state("mercari", paused=False)
    await mon.run_cycle()
    assert len(bot.sent) == 1


async def test_cycles_never_overlap(repo):
    class SlowClient(FakeClient):
        async def search(self, query):
            await asyncio.sleep(0.05)
            return await super().search(query)

    mon = make_monitor(repo, SlowClient("mercari", {}), FakeBot())
    r1, r2 = await asyncio.gather(mon.run_cycle(), mon.run_cycle())
    assert sorted([r1.skipped or "", r2.skipped or ""]) == ["", "previous cycle still running"]


async def test_all_brands_and_products_are_searched(repo, brands_config):
    client = FakeClient("yahoo", {})
    await make_monitor(repo, client, FakeBot()).run_cycle()
    for jp in ["ルイヴィトン", "シャネル", "グッチ", "エルメス"]:
        for word in ["バッグ", "サングラス", "メガネ"]:
            assert f"{jp} {word}" in client.calls
    merc = FakeClient("mercari", {})
    await make_monitor(repo, merc, FakeBot()).run_cycle()
    assert merc.calls == ["ルイヴィトン", "シャネル", "グッチ", "エルメス"]  # one search per brand


async def test_products_go_to_their_topics(repo):
    client = FakeClient("mercari", {LV: [raw(ext="m1"), raw(ext="m2", title="ルイヴィトン サングラス Z1234")]})
    bot = FakeBot()
    await mark_seen_before(repo, "mercari")
    await make_monitor(repo, client, bot).run_cycle()
    topics = {m["text"].split("FOUND")[0].split()[-1]: m["topic"] for m in bot.sent}
    assert topics == {"BAGS": 2, "SUNGLASSES": 3}
    assert all(m["chat_id"] == "-100123" for m in bot.sent)
