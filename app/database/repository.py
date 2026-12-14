"""All database access goes through this class."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.database.models import (
    ExchangeRate,
    JobRun,
    Listing,
    MonitoringState,
    NotificationHistory,
    NotificationStatus as S,
    Reminder,
    utcnow,
)


class Repository:
    def __init__(self, sessions: async_sessionmaker):
        self.sessions = sessions

    # ---------- listings ----------
    async def insert_listing(self, data: dict[str, Any]) -> Listing | None:
        """Insert atomically. Returns None when the listing already exists
        (same marketplace+id or same URL) – the unique constraints decide,
        so two concurrent inserts can never both succeed."""
        async with self.sessions() as s:
            stmt = sqlite_insert(Listing).values(**data).on_conflict_do_nothing()
            res = await s.execute(stmt)
            await s.commit()
            if res.rowcount != 1:
                return None
            return await s.scalar(
                select(Listing).where(
                    Listing.marketplace == data["marketplace"],
                    Listing.external_listing_id == data["external_listing_id"],
                )
            )

    async def get_or_insert(self, data: dict[str, Any]) -> Listing:
        """For the auctions digest: the stored row if the listing is known, else a new
        DIGEST row. Known rows only get their price/bids/end time refreshed."""
        row = await self.insert_listing(data)
        if row is not None:
            return row
        async with self.sessions() as s:
            row = await s.scalar(select(Listing).where(
                Listing.marketplace == data["marketplace"],
                Listing.external_listing_id == data["external_listing_id"]))
            if row is not None:
                row.price = data.get("price", row.price)
                row.bid_count = data.get("bid_count", row.bid_count)
                row.ends_at = data.get("ends_at", row.ends_at)
                await s.commit()
            return row

    async def existing_ids(self, marketplace: str, ids: list[str]) -> set[str]:
        if not ids:
            return set()
        async with self.sessions() as s:
            rows = await s.scalars(
                select(Listing.external_listing_id).where(
                    Listing.marketplace == marketplace, Listing.external_listing_id.in_(ids)
                )
            )
            return set(rows)

    async def get_listing(self, listing_id: int) -> Listing | None:
        async with self.sessions() as s:
            return await s.get(Listing, listing_id)

    async def latest_with_image(self, product: str | None = None, marketplace: str | None = None) -> Listing | None:
        """Newest stored listing that has a photo (used by /test). Read-only."""
        conds = [Listing.image_url.is_not(None)]
        if product:
            conds.append(Listing.product == product)
        if marketplace:
            conds.append(Listing.marketplace == marketplace)
        async with self.sessions() as s:
            return await s.scalar(
                select(Listing)
                .where(*conds)
                .order_by(Listing.published_at.desc(), Listing.id.desc())
                .limit(1)
            )

    async def update_listing(self, listing_id: int, **values: Any) -> None:
        async with self.sessions() as s:
            await s.execute(update(Listing).where(Listing.id == listing_id).values(**values))
            await s.commit()

    async def cross_candidates(self, brand: str, other_than: str, since: datetime) -> list[Listing]:
        live = (S.SENT, S.PENDING, S.SENDING, S.FAILED, S.UNCERTAIN)
        async with self.sessions() as s:
            rows = await s.scalars(
                select(Listing).where(
                    Listing.brand == brand,
                    Listing.marketplace != other_than,
                    Listing.first_seen_at >= since,
                    Listing.notification_status.in_(live),
                )
            )
            return list(rows)

    # ---------- notifications ----------
    async def listings_to_notify(self, marketplace: str, max_attempts: int, limit: int = 50) -> list[Listing]:
        async with self.sessions() as s:
            rows = await s.scalars(
                select(Listing)
                .where(
                    Listing.marketplace == marketplace,
                    Listing.notification_status.in_(S.RETRYABLE),
                    Listing.notify_attempts < max_attempts,
                )
                .order_by(Listing.first_seen_at, Listing.id)
                .limit(limit)
            )
            return list(rows)

    async def claim(self, listing_id: int) -> bool:
        """Move pending/failed -> sending. Only one caller can win."""
        async with self.sessions() as s:
            res = await s.execute(
                update(Listing)
                .where(Listing.id == listing_id, Listing.notification_status.in_(S.RETRYABLE))
                .values(notification_status=S.SENDING)
            )
            await s.commit()
            return res.rowcount == 1

    async def mark_sent(
        self, listing_id: int, chat_id: str, message_id: int | None,
        usd: float | None = None, gel: float | None = None,
    ) -> None:
        now = utcnow()
        async with self.sessions() as s:
            await s.execute(
                update(Listing)
                .where(Listing.id == listing_id)
                .values(
                    notification_status=S.SENT,
                    notified_at=now,
                    notify_attempts=Listing.notify_attempts + 1,
                )
            )
            s.add(NotificationHistory(
                listing_id=listing_id, telegram_chat_id=chat_id, sent_at=now, status=S.SENT,
                telegram_message_id=message_id, price_usd=usd, price_gel=gel,
            ))
            await s.commit()

    async def mark_failed(self, listing_id: int, chat_id: str, error: str, max_attempts: int) -> str:
        async with self.sessions() as s:
            listing = await s.get(Listing, listing_id)
            attempts = (listing.notify_attempts if listing else 0) + 1
            status = S.GAVE_UP if attempts >= max_attempts else S.FAILED
            await s.execute(
                update(Listing).where(Listing.id == listing_id)
                .values(notification_status=status, notify_attempts=attempts)
            )
            s.add(NotificationHistory(
                listing_id=listing_id, telegram_chat_id=chat_id, status=S.FAILED, error_message=error[:1000],
            ))
            await s.commit()
            return status

    async def release_claim(self, listing_id: int) -> None:
        """Put a claimed listing back without counting an attempt (e.g. paused)."""
        await self.update_listing(listing_id, notification_status=S.PENDING)

    async def recover_stuck(self, marketplace: str) -> int:
        """A listing left in 'sending' means the process stopped during a send.
        Telegram may already have delivered it, so it is NOT resent."""
        async with self.sessions() as s:
            res = await s.execute(
                update(Listing)
                .where(Listing.marketplace == marketplace, Listing.notification_status == S.SENDING)
                .values(notification_status=S.UNCERTAIN)
            )
            await s.commit()
            return res.rowcount or 0

    # ---------- monitoring state ----------
    async def get_state(self, marketplace: str) -> MonitoringState:
        async with self.sessions() as s:
            state = await s.get(MonitoringState, marketplace)
            if state is None:
                await s.execute(
                    sqlite_insert(MonitoringState)
                    .values(marketplace=marketplace, status="idle", paused=False, consecutive_blocks=0)
                    .on_conflict_do_nothing()
                )
                await s.commit()
                state = await s.get(MonitoringState, marketplace)
            return state

    async def update_state(self, marketplace: str, **values: Any) -> None:
        await self.get_state(marketplace)
        async with self.sessions() as s:
            await s.execute(
                update(MonitoringState).where(MonitoringState.marketplace == marketplace).values(**values)
            )
            await s.commit()

    async def all_states(self) -> list[MonitoringState]:
        async with self.sessions() as s:
            return list(await s.scalars(select(MonitoringState).order_by(MonitoringState.marketplace)))

    async def stats(self, marketplace: str) -> dict[str, int]:
        since = utcnow() - timedelta(hours=24)
        async with self.sessions() as s:
            rows = await s.execute(
                select(Listing.notification_status, func.count())
                .where(Listing.marketplace == marketplace)
                .group_by(Listing.notification_status)
            )
            out = {k: v for k, v in rows.all()}
            out["sent_24h"] = await s.scalar(
                select(func.count()).select_from(Listing).where(
                    Listing.marketplace == marketplace,
                    Listing.notification_status == S.SENT,
                    Listing.notified_at >= since,
                )
            ) or 0
            return out

    # ---------- reminders ----------
    async def add_reminder(self, listing_id: int, user_id: int, user_name: str, remind_at: datetime) -> bool:
        """False when this user already has a reminder for this listing."""
        async with self.sessions() as s:
            res = await s.execute(sqlite_insert(Reminder).values(
                listing_id=listing_id, user_id=user_id, user_name=user_name[:100],
                remind_at=remind_at, sent=False, created_at=utcnow(),
            ).on_conflict_do_nothing())
            await s.commit()
            return res.rowcount == 1

    async def due_reminders(self, now: datetime) -> list[tuple[Reminder, Listing]]:
        async with self.sessions() as s:
            rows = await s.execute(
                select(Reminder, Listing).join(Listing, Listing.id == Reminder.listing_id)
                .where(Reminder.sent.is_(False), Reminder.remind_at <= now)
                .order_by(Reminder.remind_at)
            )
            return [(r, l) for r, l in rows.all()]

    async def mark_reminder_sent(self, reminder_id: int) -> None:
        async with self.sessions() as s:
            await s.execute(update(Reminder).where(Reminder.id == reminder_id).values(sent=True))
            await s.commit()

    # ---------- once-a-day jobs ----------
    async def claim_job(self, job: str, run_date: str) -> bool:
        """True only for the first caller of this job on this date."""
        async with self.sessions() as s:
            res = await s.execute(sqlite_insert(JobRun).values(
                job=job, run_date=run_date, started_at=utcnow()).on_conflict_do_nothing())
            await s.commit()
            return res.rowcount == 1

    async def finish_job(self, job: str, run_date: str, result: str) -> None:
        async with self.sessions() as s:
            await s.execute(update(JobRun).where(JobRun.job == job, JobRun.run_date == run_date)
                            .values(finished_at=utcnow(), result=result[:2000]))
            await s.commit()

    # ---------- exchange rates ----------
    async def save_rates(self, rates: dict[str, str], quote: str, source: str, rate_date: str | None) -> None:
        """rates: base currency -> units of `quote` per 1 unit of base."""
        now = utcnow()
        async with self.sessions() as s:
            for base, rate in rates.items():
                s.add(ExchangeRate(base=base, quote=quote, rate=str(rate), source=source,
                                   rate_date=rate_date, fetched_at=now))
            await s.commit()

    async def latest_rates(self, bases: list[str], quote: str) -> dict[str, ExchangeRate]:
        out: dict[str, ExchangeRate] = {}
        async with self.sessions() as s:
            for b in bases:
                row = await s.scalar(
                    select(ExchangeRate)
                    .where(ExchangeRate.base == b, ExchangeRate.quote == quote)
                    .order_by(ExchangeRate.fetched_at.desc(), ExchangeRate.id.desc())
                    .limit(1)
                )
                if row is not None:
                    out[b] = row
        return out
