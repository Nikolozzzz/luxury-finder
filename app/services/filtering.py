"""Decides whether a listing is a monitored product (bag, sunglasses …) of a monitored brand."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from app.config.brands import Brand, BrandsConfig, Product
from app.marketplaces.base import RawListing


def normalize(text: str | None) -> str:
    """NFKC (full-width → half-width), lower case, single spaces, no middle dots."""
    if not text:
        return ""
    t = unicodedata.normalize("NFKC", text).lower()
    t = t.replace("・", "").replace("･", "")
    return re.sub(r"\s+", " ", t).strip()


def _contains(haystack: str, needle: str) -> bool:
    n = normalize(needle)
    if not n:
        return False
    if n.isascii():
        # word boundary for latin names, so "rado" does not match "paradox"
        return re.search(rf"(?<![a-z0-9]){re.escape(n)}(?![a-z0-9])", haystack) is not None
    return n in haystack


@dataclass(frozen=True)
class FilterResult:
    accepted: bool
    brand_key: str | None = None
    reason: str = ""
    product: str | None = None


class ListingFilter:
    def __init__(self, config: BrandsConfig):
        self.config = config

    def find_brand(self, listing: RawListing, expected: str | None = None) -> Brand | None:
        text = normalize(f"{listing.title} {listing.brand_hint or ''}")
        brands = self.config.enabled_brands
        if expected:  # check the brand we searched for first
            brands = sorted(brands, key=lambda b: b.key != expected)
        for brand in brands:
            if any(_contains(text, name) for name in brand.all_names):
                return brand
        return None

    def excluded_by(self, listing: RawListing, brand: Brand) -> str | None:
        text = normalize(listing.title)
        for phrase in (*self.config.global_excluded_keywords, *brand.excluded_keywords):
            if normalize(phrase) and normalize(phrase) in text:
                return phrase
        return None

    def find_product(self, listing: RawListing) -> Product | None:
        """Marketplace category first (most reliable), then category names, then title words."""
        products = self.config.enabled_products
        cats = set(listing.category_ids)
        for p in products:
            if p.category_ids and cats & p.category_ids:
                return p
        names = normalize(" ".join(listing.category_names))
        if names:
            for p in products:
                if any(normalize(w) in names for w in p.category_names):
                    return p
        text = normalize(listing.title)
        for p in products:
            if any(_contains(text, w) for w in p.title_keywords):
                return p
        return None

    def out_of_price_range(self, listing: RawListing) -> str | None:
        """Only JPY prices are checked (Mercari/Yahoo); other currencies pass."""
        lo, hi = self.config.price_min_jpy, self.config.price_max_jpy
        if listing.price is None or listing.currency != "JPY":
            return None
        if lo is not None and listing.price < lo:
            return f"price below ¥{lo:,}"
        if hi is not None and listing.price > hi:
            return f"price above ¥{hi:,}"
        return None

    def check(self, listing: RawListing, expected_brand: str | None = None) -> FilterResult:
        brand = self.find_brand(listing, expected_brand)
        if brand is None:
            return FilterResult(False, None, "brand not in title")
        price_reason = self.out_of_price_range(listing)
        if price_reason:
            return FilterResult(False, brand.key, price_reason)
        phrase = self.excluded_by(listing, brand)
        if phrase:
            return FilterResult(False, brand.key, f"excluded: {phrase}")
        product = self.find_product(listing)
        if product is None:
            return FilterResult(False, brand.key, "not a monitored product")
        text = normalize(listing.title)
        if any(_contains(text, k) for k in product.keep_keywords):
            return FilterResult(True, brand.key, product=product.key)
        for phrase in product.excluded_keywords:
            if normalize(phrase) and normalize(phrase) in text:
                return FilterResult(False, brand.key, f"excluded: {phrase}", product.key)
        return FilterResult(True, brand.key, product=product.key)


# ---------- model numbers ----------
_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.\-/]{2,}[A-Za-z0-9]")
_NOT_MODELS = re.compile(
    r"^(\d{1,3}(mm|g|cm|k|m|μm|um)|k?1[48]k?|750|925|pt\d+|\d{1,2}(石|jewels)|"
    r"19\d\d|20\d\d|\d{1,3}(%|円)|ss|qz|at|vintage)$",
    re.I,
)


def extract_models(title: str, brand: Brand | None = None) -> list[str]:
    """Model numbers in a title, strongest first. Brand regexes win;
    otherwise tokens that mix letters and digits (e.g. CD033180, L4.637.2)."""
    text = unicodedata.normalize("NFKC", title)
    found: list[str] = []
    if brand:
        for pat in brand.model_patterns:
            for m in pat.finditer(text):
                found.append(m.group(0).upper())
    for tok in _TOKEN_RE.findall(text):
        t = tok.upper().strip(".-/")
        if _NOT_MODELS.match(t) or len(t) < 4:
            continue
        has_digit = any(c.isdigit() for c in t)
        has_alpha = any(c.isalpha() for c in t)
        dotted = "." in t and sum(c.isdigit() for c in t) >= 4
        if has_digit and (has_alpha or dotted) and sum(c.isdigit() for c in t) >= 3:
            found.append(t)
    names = {normalize(n).upper() for n in brand.all_names} if brand else set()
    out: list[str] = []
    for f in found:
        if f not in out and f not in names:
            out.append(f)
    return out
