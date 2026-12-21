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

SWEEP_SECONDS = 0.8  # long enough to straddle the 0.2 s probe with room to spare
BIG_BARS = 20_000
LONG = 300  # every combination's long window; shorts run 2..LONG-1


def _write_long_series(path, n: int) -> None:
    """A seeded random walk of `n` daily bars, so engine time scales with `n`."""
    import csv
    import random
    from datetime import date, timedelta

    rng = random.Random(7)
    price, day = 100.0, date(1850, 1, 1)
    with path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Date", "Open", "High", "Low", "Close", "Volume"])
        for _ in range(n):
            price *= 1.0 + rng.gauss(0.0, 0.01)
            w.writerow([day.isoformat(), price, price, price, price, 1000])
            day += timedelta(days=1)


def _sweep_lasting(seconds: float) -> dict:
    """A /sweep request that keeps the engine busy for about `seconds`.

    Debug and release builds of the bindings differ ~20x in speed, so a fixed
    grid either finishes before the probe looks (release) or crawls (debug).
    The grid is sized on this build from the *marginal* cost of a combination:
    a call also pays a fixed cost (parsing the candles) that timing a single
    combination would count as compute, undersizing the grid.
    """
    import json
    import math

    import backtesting_py as bt
    from api.datasets import load_dataset

    candles = json.dumps(load_dataset("BIG.csv"))
    off = json.dumps({"enabled": False, "trials_override": None})

    def timed(k: int) -> float:
        grid = json.dumps([{"type": "ma_sma", "short_window": 2 + i, "long_window": LONG}
                           for i in range(k)])
        t0 = time.perf_counter()
        bt.run_sweep(grid, candles, 10_000.0, 0.0, 0.0, "next_open", off, "equity")
        return time.perf_counter() - t0

    t1, t9 = timed(1), timed(9)
    per_combo = max((t9 - t1) / 8, 1e-6)
    fixed = max(t1 - per_combo, 0.0)
    n = min(max(math.ceil((seconds - fixed) / per_combo), 2), LONG - 3)  # short 2..n+1 < LONG
    if fixed + n * per_combo < seconds / 2:
        pytest.skip(f"engine too fast to straddle the probe ({n} combos ≈ "
                    f"{fixed + n * per_combo:.2f}s)")
    return {
        "dataset": "BIG.csv",
        "strategy_type": "ma_sma",
        "param_ranges": {
            "short_window": {"min": 2, "max": 1 + n, "step": 1},
            "long_window": {"min": LONG, "max": LONG, "step": 1},
        },
    }


def test_health_answers_promptly_while_a_big_sweep_runs(monkeypatch, tmp_path):
    monkeypatch.setenv("RUSTY_FINANCE_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("RUSTY_FINANCE_DATA_DIR", str(tmp_path))
    _write_long_series(tmp_path / "BIG.csv", BIG_BARS)
    big_sweep = _sweep_lasting(SWEEP_SECONDS)
    from api.main import app

    async def scenario():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            sweep = asyncio.create_task(client.post("/sweep", json=big_sweep, timeout=120))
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


# ─── Everything else that used to run on the loop (P1) ─────────────────────────
#
# Each case makes one piece of blocking work slow — reading a CSV, or a Python
# strategy's next() — and checks the event loop still wakes on time while the
# request runs. A blocked loop sleeps for the whole stall, not 0.2 s.

import textwrap  # noqa: E402

STALL = 0.5  # seconds of blocking work; a blocked loop sleeps at least this long

SMA = {"type": "ma_sma", "short_window": 5, "long_window": 20}


async def _loop_stall(client, send) -> tuple[float, object]:
    """How long a 0.2 s sleep takes while `send()` is in flight, and its response."""
    request = asyncio.create_task(send(client))
    t0 = time.perf_counter()
    await asyncio.sleep(0.2)
    slept = time.perf_counter() - t0
    return slept, await request


def _run(send, setup=None):
    from api.main import app

    async def scenario():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            if setup is not None:
                await setup(client)
            return await _loop_stall(client, send)

    return asyncio.run(scenario())


@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("RUSTY_FINANCE_DB", str(tmp_path / "t.db"))
    monkeypatch.delenv("RUSTY_FINANCE_DATA_DIR", raising=False)
    monkeypatch.delenv("RUSTY_FINANCE_BROKER", raising=False)


@pytest.fixture()
def slow_csv(monkeypatch):
    """Make every dataset read block for STALL seconds, from the moment it's on."""
    # The one parser every reader calls through its module at call time, so
    # this reaches them all, whatever was imported before.
    from api import marketdata

    real = marketdata.parse_csv
    state = {"on": False}

    def slow(path):
        if state["on"]:
            time.sleep(STALL)
        return real(path)

    monkeypatch.setattr(marketdata, "parse_csv", slow)
    return state


def _post(path, body):
    return lambda c: c.post(path, json=body, timeout=60)


SLOW_READ_REQUESTS = {
    "sweep": _post("/sweep", {
        "dataset": "AAPL.csv", "strategy_type": "ma_sma",
        "param_ranges": {"short_window": {"min": 5, "max": 5, "step": 1},
                         "long_window": {"min": 20, "max": 20, "step": 1}},
    }),
    "walkforward": _post("/walkforward", {
        "dataset": "AAPL.csv", "strategy_type": "ma_sma",
        "param_ranges": {"short_window": {"min": 5, "max": 5, "step": 1},
                         "long_window": {"min": 20, "max": 20, "step": 1}},
    }),
    "portfolio": _post("/portfolio", {
        "assets": [
            {"symbol": "AAPL", "source": {"kind": "dataset", "name": "AAPL.csv"}, "strategy": SMA},
            {"symbol": "MSFT", "source": {"kind": "dataset", "name": "MSFT.csv"}, "strategy": SMA},
        ],
        "benchmark_symbol": "SPY.csv",
    }),
    "trade_tick": _post("/trade/tick", {
        "plan_id": "p", "items": [{"dataset": "AAPL.csv", "strategy": SMA, "cash_allocation": 1000}],
    }),
    "trade_plans": _post("/trade/plans", {
        "plan_id": "p", "items": [{"dataset": "AAPL.csv", "strategy": SMA, "cash_allocation": 1000}],
    }),
}


@pytest.mark.parametrize("name", sorted(SLOW_READ_REQUESTS))
def test_dataset_reads_do_not_block_the_event_loop(name, env, slow_csv):
    slow_csv["on"] = True
    slept, resp = _run(SLOW_READ_REQUESTS[name])
    assert resp.status_code == 200, resp.text
    assert slept < STALL, f"{name}: event loop blocked for {slept:.2f}s by a dataset read"


def test_the_soak_reports_next_open_lookup_does_not_block_the_event_loop(env, slow_csv):
    import api.db as db

    async def an_order_with_a_signal_date(_client):
        intent = await db.record_intent(
            plan_id="p", symbol="AAPL", strategy="s", side="buy", qty=1.0, price=100.0,
            signal="buy", reason="r", status="filled", reached_broker=True,
            signal_date="2024-01-02",
        )
        order = await db.record_order(
            plan_id="p", symbol="AAPL", strategy="s", side="buy", qty=1.0,
            broker="dry_run", status="submitting", intent_id=intent, client_order_id="c",
        )
        await db.update_order_state(order, "filled", 1.0, 101.0, broker_order_id="b")
        slow_csv["on"] = True

    slept, resp = _run(lambda c: c.get("/trade/soak", params={"plan_id": "p"}),
                       setup=an_order_with_a_signal_date)
    assert resp.status_code == 200, resp.text
    assert resp.json()["slippage_bps"]["vs_next_open"]["samples"] == 1
    assert slept < STALL, f"event loop blocked for {slept:.2f}s by the soak's CSV read"


SLEEPY = """
    import time
    from api.sdk import Strategy

    class Sleepy(Strategy):
        def next(self, bar):
            time.sleep(0.0005)  # a strategy doing real work per bar
            return 0.0
"""


def test_a_slow_python_strategy_does_not_block_a_trade_tick(env, tmp_path):
    """latest_signal runs the strategy over the whole history. On the loop, a
    slow Python strategy froze every other request — the scheduler included."""
    from api import strategy_registry as sr

    strategies = tmp_path / "strategies"
    strategies.mkdir()
    (strategies / "sleepy.py").write_text(textwrap.dedent(SLEEPY))
    body = {"plan_id": "p", "items": [
        {"dataset": "AAPL.csv", "strategy": {"type": "py:sleepy"}, "cash_allocation": 1000},
    ]}
    with sr.use_registry(sr.Registry(strategies)):
        slept, resp = _run(_post("/trade/tick", body))
    assert resp.status_code == 200, resp.text
    assert slept < 0.5, f"event loop blocked for {slept:.2f}s by the strategy"
