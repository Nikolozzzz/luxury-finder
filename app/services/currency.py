"""JPY / CNY → USD / GEL conversion.

Source: the National Bank of Georgia official rates (GEL per unit of each
currency). X→GEL comes straight from NBG; X→USD is the NBG cross rate
(GEL per X ÷ GEL per USD). Rates are cached in the database and refreshed
every CURRENCY_REFRESH_MINUTES. If NBG is down, the last cached rates are
used. Rates are never invented.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Protocol

import httpx

from app.database.models import utcnow
from app.database.repository import Repository

log = logging.getLogger(__name__)

NBG_URL = "https://nbg.gov.ge/gw/api/ct/monetarypolicy/currencies/en/json/"
SOURCES = ("JPY", "CNY")  # listing currencies
QUOTE = "GEL"             # stored as GEL per 1 unit
CENTS = Decimal("0.01")


@dataclass(frozen=True)
class RateSet:
    gel_per: dict[str, Decimal]  # currency -> GEL per 1 unit (GEL itself = 1)
    source: str
    rate_date: str | None
    fetched_at: datetime | None = None

    def rate(self, base: str, target: str) -> Decimal | None:
        """Units of `target` for 1 unit of `base`, or None if a rate is missing."""
        if base == target:
            return Decimal(1)
        b, t = self.gel_per.get(base), self.gel_per.get(target)
        if b is None or t is None or t == 0:
            return None
        return b / t


class RateProvider(Protocol):
    name: str

    async def fetch(self, codes: list[str]) -> RateSet: ...


def nbg_rates(payload: list[dict]) -> RateSet:
    """Turn the NBG JSON answer into GEL-per-unit rates."""
    if not payload or "currencies" not in payload[0]:
        raise ValueError("unexpected NBG payload")
    gel_per: dict[str, Decimal] = {"GEL": Decimal(1)}
    for c in payload[0]["currencies"]:
        qty = Decimal(str(c.get("quantity") or 1))
        gel_per[c["code"]] = Decimal(str(c["rate"])) / qty
    date = str(payload[0].get("date", ""))[:10] or None
    return RateSet(gel_per, "National Bank of Georgia", date)


class NBGProvider:
    name = "National Bank of Georgia"

    def __init__(self, timeout: float = 15.0):
        self.timeout = timeout

    async def fetch(self, codes: list[str]) -> RateSet:
        params = [("currencies", c) for c in sorted(set(codes) - {"GEL"})]
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            r = await client.get(NBG_URL, params=params)
            r.raise_for_status()
            return nbg_rates(r.json())


def round2(value: Decimal) -> Decimal:
    return value.quantize(CENTS, rounding=ROUND_HALF_UP)


class CurrencyService:
    def __init__(self, repo: Repository, provider: RateProvider, targets: list[str], refresh_minutes: int):
        self.repo = repo
        self.provider = provider
        self.targets = targets  # shown in messages, e.g. USD, GEL
        self.refresh_every = timedelta(minutes=refresh_minutes)

    @property
    def codes(self) -> list[str]:
        return sorted({*SOURCES, *self.targets} - {QUOTE})

    async def latest(self) -> RateSet | None:
        rows = await self.repo.latest_rates(self.codes, QUOTE)
        if not rows:
            return None
        newest = max(r.fetched_at for r in rows.values())
        any_row = next(iter(rows.values()))
        gel_per = {code: Decimal(r.rate) for code, r in rows.items()}
        gel_per[QUOTE] = Decimal(1)
        return RateSet(gel_per, any_row.source, any_row.rate_date, newest)

    async def refresh(self, force: bool = False) -> RateSet | None:
        """Fetch new rates if the cache is old. On failure keep the cache."""
        current = await self.latest()
        if not force and current and current.fetched_at and utcnow() - current.fetched_at < self.refresh_every:
            return current
        try:
            fresh = await self.provider.fetch(self.codes)
        except Exception as e:
            log.warning("exchange rate refresh failed, using cached rates", extra={"error": repr(e)})
            return current
        rates = {c: str(v) for c, v in fresh.gel_per.items() if c in self.codes}
        if not rates:
            return current
        await self.repo.save_rates(rates, QUOTE, fresh.source, fresh.rate_date)
        log.info("exchange rates updated", extra={"gel_per": rates})
        return await self.latest()

    def convert(self, amount: int | None, currency: str, rates: RateSet | None) -> dict[str, Decimal]:
        """amount in `currency` → {target: value}; targets without a rate are left out."""
        if rates is None or amount is None:
            return {}
        out: dict[str, Decimal] = {}
        for t in self.targets:
            r = rates.rate(currency, t)
            if r is not None and t != currency:
                out[t] = round2(Decimal(amount) * r)
        return out
