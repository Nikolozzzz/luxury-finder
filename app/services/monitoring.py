"""One monitoring cycle for one marketplace.

search every keyword → filter → drop repeats → store (unique constraints)
→ cross-marketplace check → send pending notifications.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import timedelta

from app.config.brands import BrandsProvider
from app.database.models import NotificationStatus as S, utcnow
from app.database.repository import Repository
from app.marketplaces.base import MarketplaceBlocked, MarketplaceClient, RawListing
from app.services.deduplication import DeduplicationService, content_hash
from app.services.filtering import ListingFilter, extract_models
from app.services.notifications import Notifier
from app.services.search import build_queries, search_with_retry

log = logging.getLogger(__name__)


@dataclass
class CycleReport:
    queries: int = 0
    queries_ok: int = 0
    found: int = 0
    accepted: int = 0
    new: int = 0
    pending: int = 0
    duplicates: int = 0
    sent: int = 0
    skipped: str | None = None
    errors: list[str] = field(default_factory=list)


class MarketplaceMonitor:
    def __init__(self, client: MarketplaceClient, repo: Repository, brands: BrandsProvider,
                 dedup: DeduplicationService, notifier: Notifier, *, request_delay: float,
                 retries: int, max_age_minutes: int, max_backoff_minutes: int):
        self.client = client
        self.marketplace = client.name
        self.repo = repo
        self.brands = brands
        self.dedup = dedup
        self.notifier = notifier
        self.request_delay = request_delay
        self.retries = retries
        self.max_age = timedelta(minutes=max_age_minutes)
        self.max_backoff = max_backoff_minutes
        self._lock = asyncio.Lock()
        self.last_report: CycleReport | None = None

    async def run_cycle(self) -> CycleReport:
        """Never raises; never runs twice at the same time."""
        if self._lock.locked():
            return CycleReport(skipped="previous cycle still running")
        async with self._lock:
            try:
                report = await self._cycle()
            except Exception as e:  # last line of defence – keep the bot alive
                log.exception("monitoring cycle crashed", extra={"marketplace": self.marketplace})
                await self.repo.update_state(self.marketplace, status="error", error_message=repr(e)[:1000],
                                             last_scan_at=utcnow())
                report = CycleReport(errors=[repr(e)])
            self.last_report = report
            return report

    async def _cycle(self) -> CycleReport:
        report = CycleReport()
        state = await self.repo.get_state(self.marketplace)
        if state.paused:
            report.skipped = "paused"
            return report
        now = utcnow()
        if state.backoff_until and state.backoff_until > now:
            report.skipped = f"backing off until {state.backoff_until:%H:%M} UTC"
            return report

        config = self.brands.get()
        filt = ListingFilter(config)
        queries = build_queries(config, self.marketplace)
        report.queries = len(queries)
        first_run = state.last_successful_scan_at is None
        accepted: dict[str, tuple[RawListing, str, str]] = {}
        blocked: str | None = None

        for i, q in enumerate(queries):
            if i and self.request_delay:
                await asyncio.sleep(self.request_delay)
            try:
                results = await search_with_retry(self.client, q, self.retries)
            except MarketplaceBlocked as e:
                blocked = str(e)
                report.errors.append(blocked)
                break
            except Exception as e:
                report.errors.append(f"{q.keyword}: {e}")
                log.warning("search failed", extra={"marketplace": self.marketplace, "keyword": q.keyword,
                                                    "error": str(e)})
                continue
            report.queries_ok += 1
            report.found += len(results)
            for raw in results:
                if raw.external_id in accepted:  # same listing from another keyword
                    continue
                verdict = filt.check(raw, expected_brand=q.brand_key)
                if verdict.accepted:
                    accepted[raw.external_id] = (raw, verdict.brand_key, verdict.product)
        report.accepted = len(accepted)

        # store
        known = await self.repo.existing_ids(self.marketplace, list(accepted))
        cutoff = utcnow() - self.max_age
        for ext_id, (raw, brand_key, product) in accepted.items():
            if ext_id in known:
                continue
            if first_run:
                status = S.SEEDED  # first scan: remember, do not announce old stock
            elif raw.published_at is not None and raw.published_at < cutoff:
                status = S.STALE
            else:
                status = S.PENDING
            brand = config.brands.get(brand_key)
            models = extract_models(raw.title, brand)
            row = await self.repo.insert_listing({
                "marketplace": self.marketplace,
                "external_listing_id": ext_id,
                "canonical_url": raw.url,
                "brand": brand_key,
                "product": product,
                "model": models[0] if models else None,
                "title": raw.title,
                "price": raw.price,
                "currency": raw.currency,
                "buy_now": raw.buy_now,
                "is_auction": raw.is_auction,
                "ends_at": raw.ends_at,
                "bid_count": raw.bid_count,
                "image_url": raw.image_url,
                "condition": raw.condition,
                "published_at": raw.published_at,
                "first_seen_at": utcnow(),
                "notification_status": status,
                "notify_attempts": 0,
                "content_hash": content_hash(brand_key, raw.title, raw.price),
            })
            if row is None:
                continue  # inserted concurrently – the database kept one copy
            report.new += 1
            if status != S.PENDING:
                continue
            await self.dedup.fingerprint(row)
            match = await self.dedup.find_cross_duplicate(row, brand)
            if match:
                other, score = match
                await self.repo.update_listing(row.id, notification_status=S.DUPLICATE,
                                               duplicate_of_id=other.id, duplicate_score=score.score)
                report.duplicates += 1
                log.info("cross-marketplace duplicate", extra={"listing_id": row.id, "duplicate_of": other.id,
                                                               "score": score.score, "reasons": score.reasons})
                continue
            report.pending += 1

        # state
        now = utcnow()
        if blocked:
            blocks = state.consecutive_blocks + 1
            minutes = min(2 ** blocks, self.max_backoff)
            await self.repo.update_state(
                self.marketplace, status="blocked", error_message=blocked, last_scan_at=now,
                consecutive_blocks=blocks, backoff_until=now + timedelta(minutes=minutes),
                **({"last_successful_scan_at": now} if report.queries_ok and not first_run else {}),
            )
            log.warning("marketplace refused requests, backing off",
                        extra={"marketplace": self.marketplace, "minutes": minutes})
        elif report.queries_ok:
            await self.repo.update_state(
                self.marketplace, status="ok" if not report.errors else "partial",
                error_message="; ".join(report.errors)[:1000] or None, last_scan_at=now,
                last_successful_scan_at=now, consecutive_blocks=0, backoff_until=None,
            )
        else:
            await self.repo.update_state(
                self.marketplace, status="error", last_scan_at=now,
                error_message=("; ".join(report.errors) or "no queries configured")[:1000],
            )

        report.sent = await self.notifier.flush(self.marketplace)
        log.info("cycle done", extra={"marketplace": self.marketplace, **{
            k: v for k, v in report.__dict__.items() if k != "errors"}, "errors": len(report.errors)})
        return report
