from __future__ import annotations

import itertools
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.config.brands import BrandsProvider, load_brands
from app.database.database import create_engine, init_db, session_factory
from app.database.models import utcnow
from app.database.repository import Repository
from app.marketplaces.base import MarketplaceClient, RawListing, SearchQuery
from app.services.currency import CurrencyService, RateSet
from app.services.deduplication import DeduplicationService
from app.services.monitoring import MarketplaceMonitor
from app.services.notifications import Formatter, Notifier

ROOT = Path(__file__).resolve().parents[1]
BRANDS_FILE = ROOT / "config" / "brands.yaml"


@pytest.fixture
def brands_config():
    return load_brands(BRANDS_FILE)


@pytest.fixture
async def repo(tmp_path):
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    await init_db(engine)
    yield Repository(session_factory(engine))
    await engine.dispose()


LV = "ルイヴィトン"           # Mercari search keyword for Louis Vuitton
LV_BAG = "ルイヴィトン バッグ"  # Yahoo search keyword for Louis Vuitton bags


def raw(marketplace="mercari", ext="m1", title="ルイヴィトン モノグラム ショルダーバッグ", price=45000,
        minutes_ago=5, cats=None, image=None, brand_hint=None, names=None, ends_in_hours=None,
        auction=False, currency="JPY") -> RawListing:
    return RawListing(
        marketplace=marketplace, external_id=ext,
        url=f"https://example.test/{marketplace}/{ext}", title=title, price=price,
        image_url=image, condition="Used", published_at=utcnow() - timedelta(minutes=minutes_ago),
        brand_hint=brand_hint, category_ids=cats or [], category_names=names or [],
        is_auction=auction, currency=currency,
        ends_at=utcnow() + timedelta(hours=ends_in_hours) if ends_in_hours is not None else None,
    )


class FakeClient(MarketplaceClient):
    """Returns canned results per keyword; can be told to fail."""

    method = "fake"

    def __init__(self, name: str, results: dict[str, list[RawListing]] | None = None, error: Exception | None = None):
        self.name = name
        self.label = name.upper()
        self.emoji = "⚪"
        self.results = results or {}
        self.error = error
        self.calls: list[str] = []

    async def search(self, query: SearchQuery) -> list[RawListing]:
        self.calls.append(query.keyword)
        if self.error:
            raise self.error
        return list(self.results.get(query.keyword, []))


class FakeBot:
    def __init__(self, fail_times: int = 0, exc: Exception | None = None):
        self.sent: list[dict] = []
        self.fail_times = fail_times
        self.exc = exc or RuntimeError("telegram down")
        self._ids = itertools.count(100)

    async def _send(self, kind, chat_id, **kw):
        if self.fail_times > 0:
            self.fail_times -= 1
            raise self.exc
        self.sent.append({"kind": kind, "chat_id": chat_id, **kw})
        return SimpleNamespace(message_id=next(self._ids))

    async def send_photo(self, chat_id, photo, caption, reply_markup=None, **kw):
        return await self._send("photo", chat_id, photo=photo, text=caption, reply_markup=reply_markup,
                                topic=kw.get("message_thread_id"))

    async def send_message(self, chat_id, text, reply_markup=None, **kw):
        return await self._send("text", chat_id, text=text, reply_markup=reply_markup,
                                topic=kw.get("message_thread_id"))

    async def send_document(self, chat_id, document, caption=None, **kw):
        return await self._send("document", chat_id, document=document, text=caption,
                                topic=kw.get("message_thread_id"))


class StaticRates:
    name = "static"

    def __init__(self, fail: bool = False):
        self.fail = fail

    async def fetch(self, codes):
        if self.fail:
            raise RuntimeError("provider down")
        from decimal import Decimal
        return RateSet({"GEL": Decimal(1), "JPY": Decimal("0.016"), "CNY": Decimal("0.38"),
                        "USD": Decimal("2.6")}, "test", "2026-12-11")


TOPICS = {"bags": 2, "sunglasses": 3, "auctions": 4}


def routes(kind: str):
    return "-100123", TOPICS.get(kind)


def make_notifier(repo, bot, max_attempts=5, photo_fetcher=None):
    brands = BrandsProvider(BRANDS_FILE)
    currency = CurrencyService(repo, StaticRates(), ["USD", "GEL"], 45)
    return Notifier(bot, routes, repo, currency, Formatter(brands.get, currency, ZoneInfo("Asia/Tbilisi")),
                    max_attempts, 0, photo_fetcher=photo_fetcher)


def make_monitor(repo, client, bot, *, dedup_enabled=True, threshold=0.8, max_attempts=5) -> MarketplaceMonitor:
    brands = BrandsProvider(BRANDS_FILE)
    notifier = make_notifier(repo, bot, max_attempts)
    dedup = DeduplicationService(repo, dedup_enabled, threshold, 7, hasher=None)
    return MarketplaceMonitor(client, repo, brands, dedup, notifier, request_delay=0, retries=0,
                              max_age_minutes=180, max_backoff_minutes=30)


async def mark_seen_before(repo, marketplace):
    """Pretend a successful scan already happened (skip first-run seeding)."""
    await repo.update_state(marketplace, last_successful_scan_at=utcnow() - timedelta(minutes=1))
