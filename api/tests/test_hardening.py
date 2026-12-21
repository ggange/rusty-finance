"""Fixes that must hold before a real venue is connected.

Each test names a failure the simulated, single-caller setup used to hide:
concurrent ticks, plan-vs-account reconciliation, a submit that dies
mid-flight, a kill switch that can't reach the venue, and a soak report that
only understood the simulated broker.
"""

import asyncio
import csv

import pytest
from fastapi.testclient import TestClient

import api.db as db
from api import broker as broker_mod
from api import trading
from api.broker import (
    BrokerOrder,
    OrderIntent,
    PersistentPaperBroker,
    SimulatedPaperBroker,
)
from api.tests.test_orders import RSI2, data_dir, db_path  # noqa: F401 (fixtures)

pytest.importorskip("backtesting_py")

ITEM = {"dataset": "BUY.csv", "strategy": RSI2, "cash_allocation": 1000.0}


def tick(plan_id, broker):
    return trading.run_tick(plan_id, trading.resolve_items([ITEM]), broker)


# ─── B1: ticks are serialized ─────────────────────────────────────────────────

class SlowBroker(SimulatedPaperBroker):
    """Yields to the event loop mid-submit, which is when a second tick sneaks in."""

    async def submit(self, intent):
        await asyncio.sleep(0.01)
        return await super().submit(intent)


def test_concurrent_ticks_on_one_plan_buy_once(db_path):
    broker = SlowBroker()

    async def both():
        return await asyncio.gather(tick("p", broker), tick("p", broker))

    asyncio.run(both())
    orders = asyncio.run(db.list_orders(plan_id="p"))
    assert [o["side"] for o in orders] == ["buy"], "second tick must see the first tick's position"


def test_concurrent_venue_submits_get_distinct_ids(db_path):
    broker = PersistentPaperBroker()
    intent = OrderIntent("BUY", "buy", 1.0, 50.0, "t", "s")

    async def many():
        return await asyncio.gather(*(broker.submit(intent) for _ in range(5)))

    ids = [o.broker_order_id for o in asyncio.run(many())]
    assert len(set(ids)) == 5
    assert len(asyncio.run(db.venue_orders_all("paper_sim"))) == 5


def test_venue_ids_continue_past_orders_from_before_the_sequence_table(db_path):
    asyncio.run(db.venue_record_order("paper_sim-1", "paper_sim", "X", "buy", 1, "filled"))
    asyncio.run(db.venue_record_order("paper_sim-2", "paper_sim", "X", "buy", 1, "filled"))
    assert asyncio.run(db.venue_next_order_seq("paper_sim")) == 3


# ─── B2: reconciliation is account-wide ───────────────────────────────────────

def test_two_plans_on_one_venue_reconcile_in_sync(db_path):
    broker = PersistentPaperBroker()
    asyncio.run(tick("alpha", broker))
    asyncio.run(tick("beta", broker))

    for plan in ("alpha", "beta"):
        rec = asyncio.run(trading.reconcile(plan, broker))
        assert rec["in_sync"] is True, rec


def test_reconcile_report_can_be_filtered_to_a_plans_symbols(db_path):
    broker = SimulatedPaperBroker()
    asyncio.run(db.upsert_position("alpha", "AAA", "s", 5.0, 10.0))
    broker._positions["ZZZ"] = {"symbol": "ZZZ", "qty": 3.0, "avg_price": 1.0}

    rec = asyncio.run(trading.reconcile("alpha", broker))
    # ZZZ is held at the venue but in no ledger: account-level drift, reported
    # for every plan since none of them can trade it safely.
    assert {d["symbol"] for d in rec["drift"]} == {"AAA", "ZZZ"}


# ─── B3: write-ahead intents and atomic fills ─────────────────────────────────

class VanishingBroker(SimulatedPaperBroker):
    """The venue accepts the order, then the response is lost on the way back."""

    def __init__(self):
        super().__init__()
        self.by_client_id: dict[str, BrokerOrder] = {}
        self.fail_next_submit = True

    async def submit(self, intent):
        order = await super().submit(intent)
        self.by_client_id[intent.client_order_id] = order
        if self.fail_next_submit:
            self.fail_next_submit = False
            raise TimeoutError("response lost")
        return order

    async def get_order_by_client_id(self, client_order_id):
        return self.by_client_id.get(client_order_id)


def test_order_row_exists_before_submit_is_answered(db_path):
    broker = VanishingBroker()
    with pytest.raises(TimeoutError):
        asyncio.run(tick("p", broker))

    [order] = asyncio.run(db.list_orders(plan_id="p"))
    assert order["status"] == "submitting"
    assert order["client_order_id"].startswith("rf-")
    assert order["broker_order_id"] is None
    # Nothing has been credited to the ledger for an unconfirmed order.
    assert asyncio.run(db.get_position("p", "BUY", trading.resolve_items([ITEM])[0]["strategy_key"])) is None


def test_lost_submit_is_recovered_by_client_order_id_on_next_tick(db_path):
    broker = VanishingBroker()
    with pytest.raises(TimeoutError):
        asyncio.run(tick("p", broker))

    result = asyncio.run(tick("p", broker))

    [order] = asyncio.run(db.list_orders(plan_id="p"))
    assert order["status"] == "filled"
    assert order["broker_order_id"] is not None
    assert result["synced_orders"][0]["from"] == "submitting"
    # The recovered fill moved the ledger, so the second tick did not buy again.
    positions = asyncio.run(db.list_positions("p"))
    assert len(positions) == 1 and positions[0]["qty"] > 0
    assert result["reconciliation"]["in_sync"] is True


def test_the_persistent_paper_venue_recovers_a_lost_submit_after_a_restart(db_path):
    """The soak venue books the fill in SQLite, then the process dies before our
    side commits. It could not look orders up by client id, so the restarted
    tick closed the order as "never reached venue" while the venue held the
    shares: permanent reconciliation drift on the broker meant for soaks."""
    from api.broker import PersistentPaperBroker

    class DiesAfterVenueBooks(PersistentPaperBroker):
        async def submit(self, intent):
            await super().submit(intent)
            raise TimeoutError("process killed before the response was handled")

    with pytest.raises(TimeoutError):
        asyncio.run(tick("p", DiesAfterVenueBooks()))

    restarted = PersistentPaperBroker()  # a fresh process: nothing held in memory
    result = asyncio.run(tick("p", restarted))

    [order] = asyncio.run(db.list_orders(plan_id="p"))
    assert order["status"] == "filled"
    assert order["broker_order_id"].startswith("paper_sim-")
    [position] = asyncio.run(db.list_positions("p"))
    assert position["qty"] > 0
    assert result["reconciliation"]["in_sync"] is True


def test_submit_the_venue_never_saw_becomes_rejected(db_path):
    class NeverArrives(SimulatedPaperBroker):
        async def submit(self, intent):
            raise ConnectionError("no route to venue")

        async def get_order_by_client_id(self, client_order_id):
            return None

    broker = NeverArrives()
    with pytest.raises(ConnectionError):
        asyncio.run(tick("p", broker))
    asyncio.run(trading.sync_open_orders("p", broker))

    [order] = asyncio.run(db.list_orders(plan_id="p"))
    assert order["status"] == "rejected"
    assert "never reached venue" in order["reason"]


def test_failed_ledger_write_rolls_back_the_whole_fill(db_path, monkeypatch):
    broker = SimulatedPaperBroker()

    async def boom(*a, **kw):
        raise RuntimeError("disk full")

    monkeypatch.setattr(db, "upsert_position", boom)
    with pytest.raises(RuntimeError):
        asyncio.run(tick("p", broker))

    [order] = asyncio.run(db.list_orders(plan_id="p"))
    # Still the write-ahead row: the fill transaction did not half-apply, and the
    # next tick will resolve it from the venue.
    assert order["status"] == "submitting"
    assert asyncio.run(db.total_realized_pnl("p")) == 0.0


# ─── B5: one broker per process ───────────────────────────────────────────────

def test_get_broker_returns_the_same_instance_until_reset(db_path):
    broker_mod.reset_broker()
    a = broker_mod.get_broker()
    assert broker_mod.get_broker() is a
    broker_mod.reset_broker()
    assert broker_mod.get_broker() is not a


def test_dry_run_books_survive_across_requests(db_path):
    broker_mod.reset_broker()
    from api.main import app

    with TestClient(app) as c:
        c.post("/trade/tick", json={"plan_id": "p", "items": [ITEM]})
        rec = c.get("/trade/reconcile", params={"plan_id": "p"}).json()
    broker_mod.reset_broker()
    assert rec["in_sync"] is True, rec


# ─── B6: the kill switch reaches the venue ────────────────────────────────────

def test_engaging_kill_switch_cancels_open_venue_orders(db_path, monkeypatch):
    class Cancels(SimulatedPaperBroker):
        canceled = False

        async def cancel_open_orders(self):
            Cancels.canceled = True
            return ["sim-1"]

    broker_mod.reset_broker()
    monkeypatch.setattr(broker_mod, "make_broker", lambda: Cancels())
    from api.main import app

    with TestClient(app) as c:
        body = c.post("/trade/killswitch", json={"engaged": True, "reason": "test"}).json()
        released = c.post("/trade/killswitch", json={"engaged": False}).json()
    broker_mod.reset_broker()

    assert Cancels.canceled is True
    assert body["engaged"] is True
    assert body["canceled_orders"] == ["sim-1"]
    assert released["canceled_orders"] == []


def _two_buy_items(data_dir):
    from api.tests.test_orders import BUY_CANDLES, write_csv

    write_csv(data_dir / "BUY2.csv", BUY_CANDLES)
    return trading.resolve_items([
        {"dataset": "BUY.csv", "strategy": RSI2, "cash_allocation": 10_000.0},
        {"dataset": "BUY2.csv", "strategy": RSI2, "cash_allocation": 10_000.0},
    ])


def test_a_kill_switch_engaged_mid_tick_stops_the_ticks_later_orders(db_path, data_dir):
    """The tick used to read the switch once, at its start. Engaged while the
    tick was submitting, it cancelled what the venue held at that moment — and
    the tick went on submitting its remaining items against its stale copy."""
    class HaltsAfterFirst(SimulatedPaperBroker):
        async def submit(self, intent):
            order = await super().submit(intent)
            await db.set_kill_switch(True, "operator halt")
            return order

    broker = HaltsAfterFirst()
    out = asyncio.run(trading.run_tick("p", _two_buy_items(data_dir), broker))

    first, second = out["results"]
    assert first["intent"]["status"] == "filled"
    assert second["intent"]["allowed"] is False
    assert "kill switch" in second["intent"]["rejected_reason"]
    assert len(broker._orders) == 1, "nothing may reach the venue after the halt"


def test_engaging_the_kill_switch_cancels_after_an_in_flight_tick_drains(db_path, data_dir):
    """Cancelling while a tick is mid-submit can miss the order that submit is
    about to place. The route waits for the tick to finish, then cancels, so
    every order the tick placed is covered by the cancel."""
    from api.main import KillSwitchRequest, set_trade_killswitch

    events: list[str] = []
    in_submit = asyncio.Event()
    release = asyncio.Event()

    class Slow(SimulatedPaperBroker):
        async def submit(self, intent):
            in_submit.set()
            await release.wait()
            events.append("submitted")
            return await super().submit(intent)

        async def cancel_open_orders(self):
            events.append("canceled")
            return []

    async def scenario():
        broker = Slow(fill_ratio=0.0)
        broker_mod._broker = broker
        try:
            tick_task = asyncio.create_task(
                trading.run_tick("p", _two_buy_items(data_dir)[:1], broker)
            )
            await in_submit.wait()
            halt = asyncio.create_task(
                set_trade_killswitch(KillSwitchRequest(engaged=True, reason="halt"))
            )
            await asyncio.sleep(0.05)
            assert not halt.done(), "the halt must wait for the in-flight tick"
            release.set()
            await tick_task
            return await halt
        finally:
            broker_mod.reset_broker()

    body = asyncio.run(scenario())
    assert body["engaged"] is True
    assert events == ["submitted", "canceled"]


def test_simulated_brokers_cancel_nothing(db_path):
    assert asyncio.run(SimulatedPaperBroker().cancel_open_orders()) == []


# ─── B8: the soak report works for any venue ──────────────────────────────────

def test_soak_reads_signal_price_from_the_intent_not_the_simulated_venue(db_path):
    broker = SimulatedPaperBroker(slippage=0.001)  # keeps no venue_orders rows
    asyncio.run(tick("p", broker))

    report = asyncio.run(trading.soak_report("p"))
    assert report["slippage_bps"]["samples"] == 1
    assert report["slippage_bps"]["mean"] == pytest.approx(10.0)


def test_soak_compares_fills_with_the_next_bars_open(db_path, data_dir):
    broker = SimulatedPaperBroker()
    asyncio.run(tick("p", broker))

    # Before the next bar exists there is nothing to compare against.
    assert asyncio.run(trading.soak_report("p"))["slippage_bps"]["vs_next_open"]["samples"] == 0

    with (data_dir / "BUY.csv").open("a", newline="") as f:
        csv.writer(f).writerow(["2024-02-01", 55.0, 55.0, 55.0, 55.0, 1000])

    nxt = asyncio.run(trading.soak_report("p"))["slippage_bps"]["vs_next_open"]
    assert nxt["samples"] == 1
    # Filled at 50 against an assumed 55 open: 909 bps *better* than assumed.
    assert nxt["mean"] == pytest.approx((50 - 55) / 55 * 10_000)


def _crypto_fill_then_next_bar(data_dir, dataset):
    from api.tests.test_orders import BUY_CANDLES, write_csv

    write_csv(data_dir / dataset, BUY_CANDLES)
    item = {"dataset": dataset, "strategy": RSI2, "cash_allocation": 1000.0}
    asyncio.run(trading.run_tick("p", trading.resolve_items([item]), SimulatedPaperBroker()))
    with (data_dir / dataset).open("a", newline="") as f:
        csv.writer(f).writerow(["2024-02-01", 55.0, 55.0, 55.0, 55.0, 1000])
    return asyncio.run(trading.soak_report("p"))["slippage_bps"]["vs_next_open"]


def test_soak_finds_the_next_open_of_a_crypto_fill(db_path, data_dir):
    """Orders carry the venue symbol, ETH/USD. Looked up as "ETH/USD.csv" the
    history was never found, so crypto fills never got a next-open sample."""
    nxt = _crypto_fill_then_next_bar(data_dir, "ETH-USD.csv")
    assert nxt["samples"] == 1
    assert nxt["mean"] == pytest.approx((50 - 55) / 55 * 10_000)


def test_soak_maps_a_registered_venue_symbol_back_to_its_dataset(db_path, data_dir):
    from api import assets

    assets.register("XBT.csv", symbol="XBT", asset_class="crypto", venue_symbol="BTC/USD")
    nxt = _crypto_fill_then_next_bar(data_dir, "XBT.csv")
    assert nxt["samples"] == 1


def test_broker_endpoint_reports_whether_fills_are_simulated(db_path):
    broker_mod.reset_broker()
    from api.main import app

    with TestClient(app) as c:
        body = c.get("/trade/broker").json()
    assert body["simulated"] is True
