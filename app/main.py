"""Entry point: python -m app.main bot|mercari|yahoo

`bot` answers commands and buttons and posts the auctions list; each
marketplace searches in its own process, so a crash or block on one never
affects the others. All share one bot token and one database.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sys

from app.config.settings import Settings, get_settings
from app.marketplaces.base import MarketplaceClient

_STD = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {"message", "asctime"}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        data = {"time": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"), "level": record.levelname,
                "logger": record.name, "msg": record.getMessage()}
        data.update({k: v for k, v in record.__dict__.items() if k not in _STD})
        if record.exc_info:
            data["exc"] = self.formatException(record.exc_info)
        return json.dumps(data, ensure_ascii=False, default=str)


def setup_logging(settings: Settings, marketplace: str) -> None:
    handler = logging.StreamHandler(sys.stdout)
    if settings.log_json:
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(logging.Formatter(f"%(asctime)s %(levelname)s [{marketplace}] %(name)s: %(message)s"))
    logging.basicConfig(level=settings.log_level.upper(), handlers=[handler], force=True)
    for noisy in ("httpx", "apscheduler.executors.default", "aiogram.event"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def make_client(marketplace: str, settings: Settings) -> MarketplaceClient:
    from app.config.brands import load_brands

    rules = load_brands(settings.brands_file).rules(marketplace)
    if marketplace == "mercari":
        from app.marketplaces.mercari import MercariClient
        return MercariClient(settings.user_agent, settings.request_timeout_seconds, rules.category_ids)
    if marketplace == "yahoo":
        from app.marketplaces.yahoo_auctions import YahooAuctionsClient
        return YahooAuctionsClient(settings.user_agent, settings.request_timeout_seconds,
                                   rules.category_id, settings.yahoo_sort_newest)
    raise SystemExit(f"unknown marketplace: {marketplace}")


USAGE = "usage: python -m app.main bot|mercari|yahoo"


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit(USAGE)
    role = sys.argv[1]
    settings = get_settings()
    setup_logging(settings, role)
    if role == "bot":
        from app.bots.factory import run_bot

        asyncio.run(run_bot(settings))
    elif role in ("mercari", "yahoo"):
        from app.bots.factory import run_worker

        asyncio.run(run_worker(role, settings, make_client(role, settings)))
    else:
        raise SystemExit(USAGE)


if __name__ == "__main__":
    main()
