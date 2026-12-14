"""Mercari Japan: renders the public search page in a headless browser.

jp.mercari.com is a client-side app: the search page itself loads its results.
We open the page like a visitor would and read the search results the page
received. We never call Mercari's API ourselves, never forge tokens, and stop
when the site refuses us.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode

from app.marketplaces.base import (
    CONDITION_LABELS,
    MarketplaceBlocked,
    MarketplaceClient,
    MarketplaceError,
    RawListing,
    SearchQuery,
)

log = logging.getLogger(__name__)

SEARCH_PAGE = "https://jp.mercari.com/search"
RESULTS_MARKER = "entities:search"

MERCARI_CONDITIONS = {
    "1": CONDITION_LABELS["new"],
    "2": CONDITION_LABELS["like_new"],
    "3": CONDITION_LABELS["good"],
    "4": CONDITION_LABELS["fair"],
    "5": CONDITION_LABELS["worn"],
    "6": CONDITION_LABELS["poor"],
}


def _int(v: Any) -> int | None:
    try:
        return int(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _epoch(v: Any) -> datetime | None:
    n = _int(v)
    if not n:
        return None
    return datetime.fromtimestamp(n, tz=timezone.utc).replace(tzinfo=None)


def item_url(item: dict[str, Any]) -> str:
    if item.get("itemType") == "ITEM_TYPE_BEYOND":  # Mercari Shops
        return f"https://jp.mercari.com/shops/product/{item['id']}"
    return f"https://jp.mercari.com/item/{item['id']}"


def item_image(item: dict[str, Any]) -> str | None:
    if item.get("itemType") == "ITEM_TYPE_MERCARI" and str(item.get("id", "")).startswith("m"):
        # full-size JPEG (Telegram does not always accept WebP by URL)
        return f"https://static.mercdn.net/item/detail/orig/photos/{item['id']}_1.jpg"
    photos = item.get("photos") or []
    if photos and photos[0].get("uri"):
        return photos[0]["uri"]
    thumbs = item.get("thumbnails") or []
    return thumbs[0] if thumbs else None


def parse_search_json(data: dict[str, Any]) -> list[RawListing]:
    if not isinstance(data, dict) or "items" not in data:
        raise MarketplaceError("Mercari search result has no 'items' (format changed?)")
    out: list[RawListing] = []
    for it in data.get("items") or []:
        if not it.get("id") or not it.get("name"):
            continue
        if it.get("status") and it["status"] != "ITEM_STATUS_ON_SALE":
            continue
        brand = (it.get("itemBrand") or {}).get("name")
        out.append(RawListing(
            marketplace="mercari",
            external_id=str(it["id"]),
            url=item_url(it),
            title=str(it["name"]).strip(),
            price=_int(it.get("price")),
            image_url=item_image(it),
            condition=MERCARI_CONDITIONS.get(str(it.get("itemConditionId")), None),
            published_at=_epoch(it.get("created")),
            brand_hint=brand,
            category_ids=[str(it["categoryId"])] if it.get("categoryId") else [],
            is_auction=bool(it.get("auction")),
        ))
    return out


class MercariClient(MarketplaceClient):
    name = "mercari"
    label = "MERCARI JAPAN"
    emoji = "🟢"
    method = "Public search page rendered in headless Chromium (newest first)"

    def __init__(self, user_agent: str, timeout: float, category_ids: tuple[str, ...]):
        self.user_agent = user_agent
        self.timeout_ms = int(timeout * 1000)
        self.category_ids = category_ids
        self._pw = None
        self._browser = None
        self._context = None
        self._lock = asyncio.Lock()

    def build_url(self, keyword: str) -> str:
        params = {"keyword": keyword, "sort": "created_time", "order": "desc", "status": "on_sale"}
        if self.category_ids:
            params["category_id"] = ",".join(self.category_ids)
        return f"{SEARCH_PAGE}?{urlencode(params, safe=',')}"

    async def _ensure_context(self):
        if self._context is not None and self._browser is not None and self._browser.is_connected():
            return self._context
        from playwright.async_api import async_playwright

        if self._pw is None:
            self._pw = await async_playwright().start()
        if self._browser is None or not self._browser.is_connected():
            self._browser = await self._pw.chromium.launch(args=["--disable-dev-shm-usage"])
        self._context = await self._browser.new_context(locale="ja-JP", user_agent=self.user_agent)

        async def _skip_heavy(route):
            if route.request.resource_type in ("image", "font", "media"):
                await route.abort()
            else:
                await route.continue_()

        await self._context.route("**/*", _skip_heavy)
        return self._context

    async def _reset(self) -> None:
        try:
            if self._context is not None:
                await self._context.close()
        except Exception:
            pass
        self._context = None

    async def search(self, query: SearchQuery) -> list[RawListing]:
        from playwright.async_api import Error as PWError, TimeoutError as PWTimeout

        async with self._lock:
            # a fresh tab per search: reusing one tab made every second search lose its results
            context = await self._ensure_context()
            page = await context.new_page()
            url = self.build_url(query.keyword)
            # The page changes its own URL right after the results arrive, and the
            # browser then drops the response body. So the body is read inside the
            # response event, the moment it arrives, not after goto() returns.
            result: asyncio.Future = asyncio.get_running_loop().create_future()

            async def on_response(r) -> None:
                if result.done() or RESULTS_MARKER not in r.url or r.request.method != "POST":
                    return
                try:
                    payload = await r.json() if r.status < 400 else None
                    if not result.done():
                        result.set_result((r.status, payload))
                except Exception as e:  # body lost – let the retry handle it
                    if not result.done():
                        result.set_exception(MarketplaceError(f"Mercari search result unreadable: {e}"))

            page.on("response", on_response)
            try:
                nav = await page.goto(url, wait_until="domcontentloaded", timeout=self.timeout_ms)
                if nav is not None and nav.status in (403, 429):
                    raise MarketplaceBlocked(f"Mercari refused the page (HTTP {nav.status})")
                status, data = await asyncio.wait_for(result, self.timeout_ms / 1000)
            except MarketplaceError:
                raise
            except (PWTimeout, asyncio.TimeoutError) as e:
                await self._reset()
                raise MarketplaceError("Mercari results did not load in time") from e
            except PWError as e:
                await self._reset()
                raise MarketplaceError(f"Mercari browser error: {e}") from e
            finally:
                page.remove_listener("response", on_response)
                if not result.done():
                    result.cancel()
                try:
                    await page.close()
                except Exception:
                    pass

            if status in (403, 429):
                raise MarketplaceBlocked(f"Mercari refused the search (HTTP {status})")
            if status >= 400:
                raise MarketplaceError(f"Mercari search HTTP {status}")
            return parse_search_json(data)

    async def close(self) -> None:
        await self._reset()
        try:
            if self._browser is not None:
                await self._browser.close()
            if self._pw is not None:
                await self._pw.stop()
        except Exception:
            pass
        self._browser = self._pw = None
