"""Common types for marketplace clients."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime


class MarketplaceError(Exception):
    """Temporary problem (network, timeout, unexpected page). Retried."""


class MarketplaceBlocked(MarketplaceError):
    """The site refused us (403/429/CAPTCHA). Never bypassed: we back off."""


@dataclass
class RawListing:
    """One listing as read from a marketplace page, already in our own shape."""

    marketplace: str
    external_id: str
    url: str
    title: str
    price: int | None
    image_url: str | None
    condition: str | None
    published_at: datetime | None  # naive UTC
    brand_hint: str | None = None  # the marketplace's own brand field, if any
    category_ids: list[str] = field(default_factory=list)
    category_names: list[str] = field(default_factory=list)
    buy_now: int | None = None
    is_auction: bool = False
    currency: str = "JPY"
    ends_at: datetime | None = None  # auctions: naive UTC end time
    bid_count: int | None = None


@dataclass(frozen=True)
class SearchQuery:
    brand_key: str
    keyword: str
    product: str | None = None  # product the keyword was built for (None = any)


class MarketplaceClient(ABC):
    name: str          # "mercari" / "yahoo"
    label: str         # shown in Telegram
    emoji: str
    method: str        # how data is collected, shown in /sources

    @abstractmethod
    async def search(self, query: SearchQuery) -> list[RawListing]:
        ...

    async def close(self) -> None:  # pragma: no cover - default no-op
        return None


MARKETPLACE_LABELS = {
    "mercari": ("🟢", "MERCARI JAPAN"),
    "yahoo": ("🔵", "YAHOO AUCTIONS JAPAN"),
    "xianyu": ("🔴", "XIANYU (闲鱼)"),
}
MARKETPLACE_TAGS = {"mercari": "#Mercari", "yahoo": "#Yahoo", "xianyu": "#Xianyu"}

# Japanese condition labels used by both marketplaces.
CONDITION_LABELS = {
    "new": "New / unused (新品、未使用)",
    "like_new": "Like new (未使用に近い)",
    "good": "No visible scratches (目立った傷や汚れなし)",
    "fair": "Some scratches (やや傷や汚れあり)",
    "worn": "Scratches / dirt (傷や汚れあり)",
    "poor": "Poor condition (全体的に状態が悪い)",
}
