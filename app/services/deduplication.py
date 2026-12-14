"""Duplicate prevention.

Level 1 – exact (always on): the database refuses a second row with the same
(marketplace, listing id) or the same URL. A listing is inserted once and
announced at most once, no matter how many keywords or cycles return it.

Level 2 – cross-marketplace (configurable): the same physical item listed on
Mercari, Yahoo and Xianyu. A confidence score is built from model number, title,
price and photo. Only a high score marks a listing as duplicate; when unsure,
the listing is kept and announced.
"""
from __future__ import annotations

import hashlib
import io
import logging
from dataclasses import dataclass
from datetime import timedelta
from difflib import SequenceMatcher

import httpx

from app.config.brands import Brand
from app.database.models import Listing, utcnow
from app.database.repository import Repository
from app.services.filtering import extract_models, normalize

log = logging.getLogger(__name__)


def content_hash(brand: str, title: str, price: int | None) -> str:
    raw = f"{brand}|{normalize(title)}|{price or ''}"
    return hashlib.sha256(raw.encode()).hexdigest()


# ---------- image fingerprint (difference hash) ----------
def dhash_bytes(data: bytes, size: int = 8) -> str | None:
    try:
        from PIL import Image
    except ImportError:  # pragma: no cover
        return None
    try:
        img = Image.open(io.BytesIO(data)).convert("L").resize((size + 1, size))
    except Exception:
        return None
    px = list(img.tobytes())
    bits = 0
    for row in range(size):
        for col in range(size):
            left = px[row * (size + 1) + col]
            right = px[row * (size + 1) + col + 1]
            bits = (bits << 1) | (1 if left > right else 0)
    return f"{bits:0{size * size // 4}x}"


def hamming(a: str, b: str) -> int:
    return bin(int(a, 16) ^ int(b, 16)).count("1")


class ImageHasher:
    def __init__(self, timeout: float = 10.0, user_agent: str = "Mozilla/5.0"):
        self._client = httpx.AsyncClient(timeout=timeout, follow_redirects=True,
                                         headers={"User-Agent": user_agent})

    async def hash_url(self, url: str | None) -> str | None:
        if not url:
            return None
        try:
            r = await self._client.get(url)
            if r.status_code != 200 or len(r.content) > 8_000_000:
                return None
            return dhash_bytes(r.content)
        except httpx.HTTPError:
            return None

    async def close(self) -> None:
        await self._client.aclose()


# ---------- scoring ----------
@dataclass(frozen=True)
class MatchScore:
    score: float
    reasons: tuple[str, ...]


def _strip_brand(title: str, brand: Brand | None) -> str:
    t = normalize(title)
    if brand:
        for n in brand.all_names:
            t = t.replace(normalize(n), " ")
    for noise in ("バッグ", "bag", "サングラス", "メガネ", "メンズ", "レディース", "美品", "極美品", "中古",
                  "正規品", "本物", "1円", "【", "】"):
        t = t.replace(noise, " ")
    return " ".join(t.split())


def score_pair(a: Listing, b: Listing, brand: Brand | None) -> MatchScore:
    """0 = clearly different, ≥ threshold (default 0.8) = same item."""
    if a.brand != b.brand:
        return MatchScore(0.0, ("different brand",))
    if a.product and b.product and a.product != b.product:
        return MatchScore(0.0, ("different product",))
    reasons: list[str] = []
    score = 0.0

    ma = set(extract_models(a.title, brand))
    mb = set(extract_models(b.title, brand))
    if ma and mb:
        if ma & mb:
            score += 0.45
            reasons.append(f"model {sorted(ma & mb)[0]}")
        else:
            return MatchScore(0.0, ("different model numbers",))

    sim = SequenceMatcher(None, _strip_brand(a.title, brand), _strip_brand(b.title, brand)).ratio()
    score += 0.25 * sim
    reasons.append(f"title {sim:.2f}")

    if a.price and b.price and a.currency == b.currency:
        diff = abs(a.price - b.price) / max(a.price, b.price)
        if diff <= 0.05:
            score += 0.15
            reasons.append("price ±5%")
        elif diff <= 0.15:
            score += 0.08
            reasons.append("price ±15%")

    if a.image_hash and b.image_hash:
        d = hamming(a.image_hash, b.image_hash)
        if d <= 6:
            score += 0.4
            reasons.append(f"photo match ({d})")
        elif d >= 20:
            score -= 0.2
            reasons.append("different photo")

    return MatchScore(round(score, 3), tuple(reasons))


class DeduplicationService:
    def __init__(self, repo: Repository, enabled: bool, threshold: float, window_days: int,
                 hasher: ImageHasher | None = None):
        self.repo = repo
        self.enabled = enabled
        self.threshold = threshold
        self.window = timedelta(days=window_days)
        self.hasher = hasher

    async def find_cross_duplicate(self, listing: Listing, brand: Brand | None) -> tuple[Listing, MatchScore] | None:
        if not self.enabled:
            return None
        candidates = await self.repo.cross_candidates(listing.brand, listing.marketplace, utcnow() - self.window)
        if not candidates:
            return None
        best: tuple[Listing, MatchScore] | None = None
        for c in candidates:
            s = score_pair(listing, c, brand)
            if best is None or s.score > best[1].score:
                best = (c, s)
        if best and best[1].score >= self.threshold:
            return best
        return None

    async def fingerprint(self, listing: Listing) -> None:
        """Store the photo hash so later listings on the other marketplace can match it."""
        if self.enabled and self.hasher and not listing.image_hash:
            h = await self.hasher.hash_url(listing.image_url)
            if h:
                listing.image_hash = h
                await self.repo.update_listing(listing.id, image_hash=h)
