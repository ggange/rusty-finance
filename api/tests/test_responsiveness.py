"""Heavy engine calls must not freeze the server (O2).

/sweep and friends used to call the Rust engine directly inside `async def`
handlers while holding the GIL, so one long sweep stalled every other request —
including the scheduler's tick. They now run in the threadpool, and the
bindings release the GIL for the duration of native compute.
"""

import asyncio
import time

import httpx
import pytest

pytest.importorskip("backtesting_py")

BIG_SWEEP = {
    "dataset": "AAPL.csv",
    "strategy_type": "ma_sma",
    "param_ranges": {
        "short_window": {"min": 2, "max": 40, "step": 1},
        "long_window": {"min": 10, "max": 200, "step": 5},
    },
}


def test_health_answers_promptly_while_a_big_sweep_runs(monkeypatch, tmp_path):
    monkeypatch.setenv("RUSTY_FINANCE_DB", str(tmp_path / "t.db"))
    monkeypatch.delenv("RUSTY_FINANCE_DATA_DIR", raising=False)
    from api.main import app

    async def scenario():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            sweep = asyncio.create_task(client.post("/sweep", json=BIG_SWEEP, timeout=120))
            # Probe the event loop itself: a 0.2 s sleep can only wake on time if
            # the sweep isn't running on (and blocking) the loop.
            t0 = time.perf_counter()
            await asyncio.sleep(0.2)
            slept = time.perf_counter() - t0
            still_running = not sweep.done()
            t1 = time.perf_counter()
            health = await client.get("/health")
            latency = time.perf_counter() - t1
            sweep_resp = await sweep
            return slept, still_running, health, latency, sweep_resp

    slept, still_running, health, latency, sweep_resp = asyncio.run(scenario())
    assert sweep_resp.status_code == 200
    assert slept < 0.5, f"event loop was blocked for {slept:.2f}s by the sweep"
    assert still_running, "sweep finished before /health was asked — not a concurrent check"
    assert health.status_code == 200
    assert latency < 0.5, f"/health took {latency:.2f}s while a sweep ran"
