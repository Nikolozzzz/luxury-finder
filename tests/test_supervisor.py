import asyncio
import sys

from app import run_all


async def test_crashed_bot_is_restarted_and_stop_is_clean(monkeypatch):
    starts = []
    real_exec = asyncio.create_subprocess_exec

    async def fake_exec(*args, **kw):
        name = args[-1]
        starts.append(name)
        # "mercari" crashes at once; "yahoo" keeps running
        code = "import sys; sys.exit(1)" if name == "mercari" else "import time; time.sleep(30)"
        return await real_exec(sys.executable, "-c", code)

    monkeypatch.setattr(run_all.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(run_all, "MIN_DELAY", 0.05)
    stop = asyncio.Event()
    tasks = [asyncio.create_task(run_all.supervise(n, stop)) for n in ("bot", "mercari", "yahoo")]
    await asyncio.sleep(0.8)
    stop.set()
    await asyncio.wait_for(asyncio.gather(*tasks), 10)
    assert starts.count("mercari") >= 2   # restarted after crashing
    assert starts.count("yahoo") == 1     # untouched by the other bot's crash
