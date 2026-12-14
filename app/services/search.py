"""Builds search queries and runs them with retries."""
from __future__ import annotations

import asyncio
import logging

from app.config.brands import BrandsConfig
from app.marketplaces.base import (
    MarketplaceBlocked,
    MarketplaceClient,
    MarketplaceError,
    RawListing,
    SearchQuery,
)

log = logging.getLogger(__name__)


def build_queries(config: BrandsConfig, marketplace: str) -> list[SearchQuery]:
    return [SearchQuery(brand_key=b, keyword=kw, product=p) for b, kw, p in config.search_terms(marketplace)]


async def search_with_retry(client: MarketplaceClient, query: SearchQuery, retries: int,
                            base_delay: float = 2.0) -> list[RawListing]:
    """Retry temporary errors with exponential backoff. A block is never retried."""
    attempt = 0
    while True:
        try:
            return await client.search(query)
        except MarketplaceBlocked:
            raise
        except MarketplaceError as e:
            if attempt >= retries:
                raise
            wait = base_delay * (2 ** attempt)
            log.info("search retry", extra={"keyword": query.keyword, "attempt": attempt + 1,
                                            "wait": wait, "error": str(e)})
            await asyncio.sleep(wait)
            attempt += 1
