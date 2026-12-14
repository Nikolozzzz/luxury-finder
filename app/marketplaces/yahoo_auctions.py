"""Yahoo! Auctions Japan: reads the public search results page.

The page is server-rendered (Next.js) and carries its results as JSON in the
<script id="__NEXT_DATA__"> tag, so one plain HTTP GET per search is enough.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode

import httpx

from app.marketplaces.base import (
    CONDITION_LABELS,
    MarketplaceBlocked,
    MarketplaceClient,
    MarketplaceError,
    RawListing,
    SearchQuery,
)

log = logging.getLogger(__name__)

SEARCH_URL = "https://auctions.yahoo.co.jp/search/search"
ITEM_URL = "https://auctions.yahoo.co.jp/jp/auction/{id}"
NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)

YAHOO_CONDITIONS = {
    "NEW": CONDITION_LABELS["new"],
    "USED10": CONDITION_LABELS["like_new"],
    "USED20": CONDITION_LABELS["good"],
    "USED40": CONDITION_LABELS["fair"],
    "USED60": CONDITION_LABELS["worn"],
    "USED80": CONDITION_LABELS["poor"],
}


def _to_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def _int(v: Any) -> int | None:
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def parse_search_html(html: str) -> list[RawListing]:
    m = NEXT_DATA_RE.search(html)
    if not m:
        raise MarketplaceError("Yahoo page has no __NEXT_DATA__ (layout changed?)")
    try:
        data = json.loads(m.group(1))
    except json.JSONDecodeError as e:
        raise MarketplaceError(f"Yahoo __NEXT_DATA__ is not JSON: {e}") from e

    props = data.get("props", {})
    state = props.get("pageProps", {}).get("initialState") or props.get("initialState") or {}
    listing = state.get("search", {}).get("items", {}).get("listing")
    if listing is None:
        raise MarketplaceError("Yahoo search data not found in page (layout changed?)")

    out: list[RawListing] = []
    for it in listing.get("items") or []:
        auction_id = it.get("auctionId")
        title = it.get("title")
        if not auction_id or not title:
            continue
        path = it.get("categoryPath") or []
        cats = [str(c.get("id")) for c in path if c.get("id") is not None]
        names = [str(c.get("name")) for c in path if c.get("name")]
        category = it.get("category") or {}
        if category.get("id") is not None:
            cats.append(str(category["id"]))
        if category.get("name"):
            names.append(str(category["name"]))
        cond = it.get("itemCondition")
        out.append(RawListing(
            marketplace="yahoo",
            external_id=str(auction_id),
            url=ITEM_URL.format(id=auction_id),
            title=str(title).strip(),
            price=_int(it.get("price")),
            buy_now=_int(it.get("buyNowPrice")),
            is_auction=not bool(it.get("isFixedPrice")),
            image_url=full_size_image(it.get("imageUrl")),
            condition=YAHOO_CONDITIONS.get(cond, cond),
            published_at=_to_utc(it.get("startTime")),
            category_ids=cats,
            category_names=names,
            ends_at=_to_utc(it.get("endTime")),
            bid_count=_int(it.get("bidCount")),
        ))
    return out


PROXY_PREFIX = "https://auc-pctr.c.yimg.jp/i/"
PAGE_SIZE = 100


def full_size_image(url: str | None) -> str | None:
    """The search page uses a 300px resize proxy; the original sits inside its path."""
    if url and url.startswith(PROXY_PREFIX):
        return "https://" + url[len(PROXY_PREFIX):].split("?", 1)[0]
    return url


def looks_blocked(status: int, html: str) -> bool:
    if status in (403, 429):
        return True
    low = html[:20000].lower()
    return "captcha" in low or "アクセスが制限" in html[:20000]


class YahooAuctionsClient(MarketplaceClient):
    name = "yahoo"
    label = "YAHOO AUCTIONS JAPAN"
    emoji = "🔵"
    method = "Public search page (server-rendered HTML), one request per keyword"

    def __init__(self, user_agent: str, timeout: float, category_id: str | None, sort_newest: bool):
        self.category_id = category_id
        self.sort_newest = sort_newest
        self._client = httpx.AsyncClient(
            headers={"User-Agent": user_agent, "Accept-Language": "ja,en;q=0.8"},
            timeout=timeout,
            follow_redirects=True,
        )

    def build_url(self, keyword: str, *, ending: bool = False, offset: int = 1) -> str:
        params: dict[str, str] = {"p": keyword, "n": str(PAGE_SIZE)}
        if self.category_id:
            params["auccat"] = self.category_id
        # Sort parameters are disallowed by Yahoo's robots.txt – only used because
        # the owner opted in (YAHOO_SORT_NEWEST).
        if ending:
            params.update({"s1": "end", "o1": "a"})  # ending soonest first
        elif self.sort_newest:
            params.update({"s1": "new", "o1": "d"})
        if offset > 1:
            params["b"] = str(offset)
        return f"{SEARCH_URL}?{urlencode(params)}"

    async def search(self, query: SearchQuery) -> list[RawListing]:
        return await self._get(self.build_url(query.keyword))

    async def search_ending(self, keyword: str, offset: int = 1) -> list[RawListing]:
        """One page of auctions for `keyword`, the ones ending soonest first."""
        return await self._get(self.build_url(keyword, ending=True, offset=offset))

    async def _get(self, url: str) -> list[RawListing]:
        try:
            resp = await self._client.get(url)
        except httpx.HTTPError as e:
            raise MarketplaceError(f"Yahoo request failed: {e!r}") from e
        if looks_blocked(resp.status_code, resp.text):
            raise MarketplaceBlocked(f"Yahoo refused the request (HTTP {resp.status_code})")
        if resp.status_code >= 400:
            raise MarketplaceError(f"Yahoo HTTP {resp.status_code}")
        return parse_search_html(resp.text)

    async def close(self) -> None:
        await self._client.aclose()
