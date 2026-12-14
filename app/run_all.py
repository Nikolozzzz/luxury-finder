"""Runs the bot and every enabled marketplace as separate processes in one
container (Railway).

Each is its own OS process: if one crashes, the others keep running and the
crashed one is restarted with a growing delay (5 s … 5 min). On SIGTERM (deploy
or stop) all children are stopped gracefully.

Run: python -m app.run_all
"""
from __future__ import annotations

import asyncio
import logging
import signal
import sys
import time

MIN_DELAY, MAX_DELAY = 5, 300
HEALTHY_AFTER = 120  # seconds of uptime that reset the restart delay

log = logging.getLogger("supervisor")


async def supervise(name: str, stop: asyncio.Event) -> None:
    delay = MIN_DELAY
    while not stop.is_set():
        started = time.monotonic()
        proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "app.main", name)
        log.info("started %s (pid %s)", name, proc.pid)
        waiter = asyncio.create_task(proc.wait())
        stopper = asyncio.create_task(stop.wait())
        await asyncio.wait({waiter, stopper}, return_when=asyncio.FIRST_COMPLETED)
        if stop.is_set():
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), 20)
                except asyncio.TimeoutError:
                    proc.kill()
            waiter.cancel()
            return
        stopper.cancel()
        uptime = time.monotonic() - started
        if uptime > HEALTHY_AFTER:
            delay = MIN_DELAY
        log.warning("%s exited with code %s after %.0fs, restarting in %ss",
                    name, proc.returncode, uptime, delay)
        try:
            await asyncio.wait_for(stop.wait(), delay)
        except asyncio.TimeoutError:
            pass
        delay = min(delay * 2, MAX_DELAY)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [supervisor] %(message)s",
                        stream=sys.stdout)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    from app.config.settings import get_settings

    roles = ["bot", *[m for m in get_settings().marketplace_list if m in ("mercari", "yahoo")]]
    await asyncio.gather(*(supervise(name, stop) for name in roles))
    log.info("all processes stopped")


if __name__ == "__main__":
    asyncio.run(main())
