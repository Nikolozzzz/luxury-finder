"""Loads config/brands.yaml and reloads it when the file changes."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Brand:
    key: str
    display_name: str
    enabled: bool
    search_keywords: tuple[str, ...]
    japanese_keywords: tuple[str, ...]
    alternative_spellings: tuple[str, ...]
    excluded_keywords: tuple[str, ...]
    model_patterns: tuple[re.Pattern[str], ...] = ()

    @property
    def all_names(self) -> tuple[str, ...]:
        """Every spelling that identifies this brand in a title."""
        return self.search_keywords + self.japanese_keywords + self.alternative_spellings


@dataclass(frozen=True)
class Product:
    """A kind of item we look for (bags, sunglasses …)."""

    key: str
    display_name: str
    emoji: str
    enabled: bool
    title_keywords: tuple[str, ...]          # words in a title that mean "this product"
    category_ids: frozenset[str] = frozenset()  # marketplace category ids of this product
    category_names: tuple[str, ...] = ()     # words in a category name (Yahoo shows the path)
    excluded_keywords: tuple[str, ...] = ()  # drop the listing for this product
    keep_keywords: tuple[str, ...] = ()      # keep it anyway when one of these is in the title


@dataclass(frozen=True)
class MarketplaceRules:
    search_with: tuple[str, ...] = ("japanese_keywords", "search_keywords")
    category_ids: tuple[str, ...] = ()
    category_id: str | None = None
    # product -> words added after the brand name, one search each ("ルイヴィトン バッグ").
    # Empty = one search per brand name, the product is decided by the filter.
    query_words: dict[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class BrandsConfig:
    brands: dict[str, Brand]
    global_excluded_keywords: tuple[str, ...]
    products: dict[str, Product] = field(default_factory=dict)
    marketplaces: dict[str, MarketplaceRules] = field(default_factory=dict)
    # Price range in JPY (current price / bid). None = no bound.
    price_min_jpy: int | None = None
    price_max_jpy: int | None = None

    @property
    def enabled_brands(self) -> list[Brand]:
        return [b for b in self.brands.values() if b.enabled]

    @property
    def enabled_products(self) -> list[Product]:
        return [p for p in self.products.values() if p.enabled]

    def rules(self, marketplace: str) -> MarketplaceRules:
        return self.marketplaces.get(marketplace, MarketplaceRules())

    def search_terms(self, marketplace: str) -> list[tuple[str, str, str | None]]:
        """(brand_key, keyword, product) to search on a marketplace, without repeats."""
        rules = self.rules(marketplace)
        enabled = {p.key for p in self.enabled_products}
        words = [(p, w) for p, ws in rules.query_words.items() if p in enabled for w in ws]
        out: list[tuple[str, str, str | None]] = []
        seen: set[str] = set()
        for brand in self.enabled_brands:
            for attr in rules.search_with:
                for kw in getattr(brand, attr, ()):
                    kw = kw.strip()
                    if not kw:
                        continue
                    for product, word in (words or [(None, "")]):
                        q = f"{kw} {word}".strip()
                        if q.lower() not in seen:
                            seen.add(q.lower())
                            out.append((brand.key, q, product))
        return out


def _tuple(v: Any) -> tuple[str, ...]:
    if not v:
        return ()
    if isinstance(v, str):
        return (v,)
    return tuple(str(x) for x in v)


def _opt_int(v: Any) -> int | None:
    return None if v is None or v == "" else int(v)


def parse_brands(data: dict[str, Any]) -> BrandsConfig:
    brands: dict[str, Brand] = {}
    for key, b in (data.get("brands") or {}).items():
        b = b or {}
        brands[key] = Brand(
            key=key,
            display_name=str(b.get("display_name") or key),
            enabled=bool(b.get("enabled", True)),
            search_keywords=_tuple(b.get("search_keywords")),
            japanese_keywords=_tuple(b.get("japanese_keywords")),
            alternative_spellings=_tuple(b.get("alternative_spellings")),
            excluded_keywords=_tuple(b.get("excluded_keywords")),
            model_patterns=tuple(re.compile(p, re.I) for p in _tuple(b.get("model_patterns"))),
        )
    products: dict[str, Product] = {}
    for key, p in (data.get("products") or {}).items():
        p = p or {}
        products[key] = Product(
            key=key,
            display_name=str(p.get("display_name") or key),
            emoji=str(p.get("emoji") or "🛍"),
            enabled=bool(p.get("enabled", True)),
            title_keywords=_tuple(p.get("title_keywords")),
            category_ids=frozenset(_tuple(p.get("category_ids"))),
            category_names=_tuple(p.get("category_names")),
            excluded_keywords=_tuple(p.get("excluded_keywords")),
            keep_keywords=_tuple(p.get("keep_keywords")),
        )
    markets: dict[str, MarketplaceRules] = {}
    for name, m in (data.get("marketplaces") or {}).items():
        m = m or {}
        markets[name] = MarketplaceRules(
            search_with=_tuple(m.get("search_with")) or ("japanese_keywords", "search_keywords"),
            category_ids=_tuple(m.get("category_ids")),
            category_id=str(m["category_id"]) if m.get("category_id") else None,
            query_words={k: _tuple(v) for k, v in (m.get("query_words") or {}).items()},
        )
    return BrandsConfig(
        brands=brands,
        global_excluded_keywords=_tuple(data.get("global_excluded_keywords")),
        products=products,
        marketplaces=markets,
        price_min_jpy=_opt_int((data.get("price_range_jpy") or {}).get("min")),
        price_max_jpy=_opt_int((data.get("price_range_jpy") or {}).get("max")),
    )


def load_brands(path: Path) -> BrandsConfig:
    with open(path, encoding="utf-8") as f:
        return parse_brands(yaml.safe_load(f) or {})


class BrandsProvider:
    """Keeps the last valid config; reloads when the file's mtime changes."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._mtime: float | None = None
        self._config = load_brands(self.path)
        self._mtime = self.path.stat().st_mtime

    def get(self) -> BrandsConfig:
        try:
            mtime = self.path.stat().st_mtime
            if mtime != self._mtime:
                self._config = load_brands(self.path)
                self._mtime = mtime
                log.info("brands.yaml reloaded", extra={"brands": len(self._config.brands)})
        except Exception:  # keep running with the previous config
            log.exception("brands.yaml reload failed, keeping previous config")
        return self._config
