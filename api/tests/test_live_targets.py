"""Python target strategies, crypto and shorts through the live tick."""

import json
import textwrap

import pytest
from fastapi.testclient import TestClient

pytest.importorskip("backtesting_py")

from api import strategy_registry as sr
from api.tests.test_trading import make_candles, write_csv


TARGET_SRC = """
    from api.sdk import Strategy, Param

    class Fixed(Strategy):
        allow_short = True
        params = {"t": Param(float, 0.5, min=-1.0, max=1.0)}
        def next(self, bar):
            return self.p.t
"""

# Target follows the close: 10 → 0.0, 14 → 0.2, 20 → 0.5, 4 → -0.3.
FOLLOW_SRC = """
    from api.sdk import Strategy

    class Follow(Strategy):
        allow_short = True
        def next(self, bar):
            return max(-1.0, min(1.0, bar.close / 20 - 0.5))
"""


@pytest.fixture()
def env(monkeypatch, tmp_path):
    data = tmp_path / "datasets"
    data.mkdir()
    write_csv(data / "FLAT.csv", make_candles([10.0] * 40))
    write_csv(data / "BTC-USD.csv", make_candles([60_000.0] * 40))
    monkeypatch.setenv("RUSTY_FINANCE_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("RUSTY_FINANCE_DATA_DIR", str(data))
    strategies = tmp_path / "strategies"
    strategies.mkdir()
    (strategies / "fixed.py").write_text(textwrap.dedent(TARGET_SRC))
    (strategies / "follow.py").write_text(textwrap.dedent(FOLLOW_SRC))
    with sr.use_registry(sr.Registry(strategies)):
        from api.main import app
        with TestClient(app, raise_server_exceptions=False) as c:
            yield c


def tick(client, items, plan="p"):
    resp = client.post("/trade/tick", json={"plan_id": plan, "items": items})
    assert resp.status_code == 200, resp.text
    return resp.json()


def item(t, dataset="FLAT.csv", cash=1_000.0, **extra):
    return {"dataset": dataset, "strategy": {"type": "py:fixed", "t": t},
            "cash_allocation": cash, **extra}


def test_a_target_buys_its_fraction_in_whole_shares(env):
    body = tick(env, [item(0.5)])
    r = body["results"][0]
    assert r["signal"] == "target" and r["target"] == 0.5
    assert (r["intent"]["side"], r["intent"]["qty"]) == ("buy", 50.0)
    assert body["positions"][0]["qty"] == 50.0


def test_an_unchanged_target_does_not_trade_again(env):
    tick(env, [item(0.5)])
    assert tick(env, [item(0.5)])["results"][0]["intent"] is None


def follow(**extra):
    return {"dataset": "FLAT.csv", "strategy": {"type": "py:follow"},
            "cash_allocation": 1_000.0, **extra}


def set_closes(tmp_path, *closes):
    write_csv(tmp_path / "datasets" / "FLAT.csv", make_candles([10.0] * 39 + list(closes)))


def test_a_new_target_rebalances(env, tmp_path):
    set_closes(tmp_path, 20.0)
    r = tick(env, [follow()])["results"][0]
    assert (r["intent"]["side"], r["intent"]["qty"]) == ("buy", 25.0)  # 0.5 × 1000 / 20
    set_closes(tmp_path, 20.0, 14.0)
    r = tick(env, [follow()])["results"][0]
    assert (r["intent"]["side"], r["intent"]["qty"]) == ("sell", 11.0)  # down to 14 shares


def test_a_short_needs_the_plan_items_consent(env):
    r = tick(env, [item(-0.5)])["results"][0]
    assert r["intent"] is None  # flat, and asked to stay flat: nothing to do
    body = tick(env, [item(-0.5, allow_short=True)], plan="q")
    assert body["positions"][0]["qty"] == -50.0
    assert body["reconciliation"]["in_sync"]


def test_covering_a_short_realizes_pnl(env, tmp_path):
    set_closes(tmp_path, 4.0)
    r = tick(env, [follow(allow_short=True)])["results"][0]
    assert (r["intent"]["side"], r["intent"]["qty"]) == ("sell", 75.0)  # -0.3 × 1000 / 4
    set_closes(tmp_path, 4.0, 10.0)
    r = tick(env, [follow(allow_short=True)])["results"][0]
    assert (r["intent"]["side"], r["intent"]["qty"]) == ("buy", 75.0)
    # Shorted at 4, covered at 10: a loss of 6 a share.
    assert r["intent"]["realized_pnl"] == pytest.approx(-450.0)


def test_crypto_trades_fractional_under_its_venue_symbol(env):
    body = tick(env, [item(1.0, dataset="BTC-USD.csv")])
    r = body["results"][0]
    assert r["symbol"] == "BTC/USD"
    assert r["intent"]["qty"] == pytest.approx(1_000 / 60_000, abs=1e-8)
    assert r["intent"]["qty"] < 1


def test_crypto_never_shorts_even_with_consent(env):
    r = tick(env, [item(-1.0, dataset="BTC-USD.csv", allow_short=True)])["results"][0]
    assert r["intent"] is None


def test_exits_pass_after_the_daily_loss_limit_is_hit(env, tmp_path):
    set_closes(tmp_path, 20.0)
    tick(env, [follow()])  # long 25 at 20
    assert env.post("/trade/limits", json={"plan_id": "p", "max_daily_loss": 1.0}).status_code == 200
    set_closes(tmp_path, 20.0, 14.0)
    r = tick(env, [follow()])["results"][0]  # trim to 14 shares: risk-reducing
    assert r["intent"]["allowed"] and r["intent"]["side"] == "sell"
    assert r["intent"]["realized_pnl"] == pytest.approx(-66.0)
    # The loss now exceeds the limit, so adding back is blocked.
    set_closes(tmp_path, 20.0, 14.0, 18.0)
    r = tick(env, [follow()])["results"][0]
    assert r["intent"]["side"] == "buy" and not r["intent"]["allowed"]
    assert "max_daily_loss" in r["intent"]["rejected_reason"]


def test_plan_items_store_short_consent_and_band(env):
    resp = env.post("/trade/plans", json={"plan_id": "s", "items": [
        item(0.5, allow_short=True, rebalance_band=0.1),
    ]})
    assert resp.status_code == 200, resp.text
    stored = env.get("/trade/plans").json()["plans"][0]["items"][0]
    assert stored["allow_short"] is True and stored["rebalance_band"] == 0.1


def test_a_real_venue_gets_no_orders_on_a_drifted_symbol(env, tmp_path):
    import asyncio

    from api import trading
    from api.broker import DryRunBroker, apply_fill

    class StrictVenue(DryRunBroker):
        """A venue that, like Alpaca paper, demands limits and allows shorting."""
        requires_limits = True

    venue = StrictVenue()
    # Something we didn't do: the venue holds shares our ledger doesn't know.
    apply_fill(venue._positions, "FLAT", "buy", 7.0, 10.0)
    env.post("/trade/limits", json={"max_position_value": 1e9, "max_daily_loss": 1e9})

    items = trading.resolve_items([follow()])
    set_closes(tmp_path, 20.0)
    items = trading.resolve_items([follow()])
    out = asyncio.run(trading.run_tick("p", items, venue))
    r = out["results"][0]
    assert r["intent"] is None
    assert "drift" in r["skipped"]
    assert not out["reconciliation"]["in_sync"]


def test_a_real_venue_without_limits_is_refused(env, tmp_path):
    import asyncio

    from api import trading
    from api.broker import DryRunBroker

    class StrictVenue(DryRunBroker):
        requires_limits = True

    set_closes(tmp_path, 20.0)
    out = asyncio.run(trading.run_tick("p", trading.resolve_items([follow()]), StrictVenue()))
    intent = out["results"][0]["intent"]
    assert not intent["allowed"] and "requires risk limits" in intent["rejected_reason"]
