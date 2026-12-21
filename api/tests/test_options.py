"""The options leg: long calls/puts driven by the underlying's signal.

Paper only, long premium only, and never backtested: the strategy still runs
on the underlying's bars; the options leg only decides how to express it.
"""

import asyncio
import json
import textwrap
from datetime import date

import pytest

from api import options
from api.risk import evaluate

TODAY = date(2026, 12, 18)


def quote(bid, ask):
    return {"latestQuote": {"bp": bid, "ap": ask}}


CHAIN = {
    "AAPL270115C00200000": quote(5.0, 5.4),   # 28 DTE, strike 200
    "AAPL270115C00210000": quote(2.0, 2.2),   # 28 DTE, strike 210
    "AAPL270219C00210000": quote(4.0, 4.4),   # 63 DTE: outside a 20–45 window
    "AAPL261224C00210000": quote(0.5, 0.6),   # 6 DTE: too close
    "AAPL270115P00190000": quote(3.0, 3.2),
    "AAPL270115C00205000": quote(0.0, 3.0),   # no bid: unpriceable, skipped
}


# ─── Pure pieces ──────────────────────────────────────────────────────────────

def test_occ_symbols_parse():
    c = options.parse_occ("AAPL270115C00212500")
    assert (c.underlying, c.expiry, c.right, c.strike) == ("AAPL", date(2027, 1, 15), "call", 212.5)
    assert options.parse_occ("AAPL") is None


def test_leg_config_validates():
    leg = options.OptionsLeg.from_dict({})
    assert (leg.dte_min, leg.dte_max, leg.roll_dte, leg.moneyness_pct) == (20, 45, 7, 0.0)
    with pytest.raises(ValueError):
        options.OptionsLeg.from_dict({"dte_min": 30, "dte_max": 10})
    with pytest.raises(ValueError):
        options.OptionsLeg.from_dict({"roll_dte": 30, "dte_min": 20})


def test_selects_the_strike_nearest_the_moneyness_target_inside_the_window():
    leg = options.OptionsLeg.from_dict({"moneyness_pct": 0.05})
    c = options.select_contract(CHAIN, 200.0, "call", leg, TODAY)
    assert c.symbol == "AAPL270115C00210000" and c.mid == pytest.approx(2.1)


def test_a_put_is_out_of_the_money_below_the_underlying():
    leg = options.OptionsLeg.from_dict({"moneyness_pct": 0.05})
    assert options.select_contract(CHAIN, 200.0, "put", leg, TODAY).symbol == "AAPL270115P00190000"


def test_no_priceable_contract_is_none():
    leg = options.OptionsLeg.from_dict({"dte_min": 100, "dte_max": 200, "roll_dte": 7})
    assert options.select_contract(CHAIN, 200.0, "call", leg, TODAY) is None


def test_contract_count_is_floored_from_premium():
    assert options.contracts_for(0.5, 1_000.0, 2.1) == 2       # 500 / 210
    assert options.contracts_for(1.0, 100.0, 2.1) == 0         # can't afford one


# ─── Planning: what to close, what to open ────────────────────────────────────

LEG = options.OptionsLeg.from_dict({"moneyness_pct": 0.05})
HELD_CALL = {"symbol": "AAPL270115C00210000", "qty": 2.0, "avg_price": 2.0}


def plan(target, held, allow_short=True, today=TODAY):
    return options.plan_orders(target, held, CHAIN, 200.0, 1_000.0, LEG, today, allow_short)


def test_a_long_target_from_nothing_buys_calls_at_mid():
    [o] = plan(1.0, [])
    assert (o.symbol, o.side, o.qty, o.limit_price) == ("AAPL270115C00210000", "buy", 4.0, 2.1)


def test_holding_the_right_contract_does_nothing():
    assert plan(0.5, [HELD_CALL]) == []


def test_flat_closes_at_the_bid_side_mid():
    [o] = plan(0.0, [HELD_CALL])
    assert (o.symbol, o.side, o.qty) == ("AAPL270115C00210000", "sell", 2.0)


def test_a_flip_closes_the_call_then_buys_puts():
    close, open_ = plan(-0.5, [HELD_CALL])
    assert (close.side, close.symbol) == ("sell", "AAPL270115C00210000")
    assert (open_.side, open_.symbol) == ("buy", "AAPL270115P00190000")


def test_puts_need_consent_for_bearish_exposure():
    [o] = plan(-0.5, [HELD_CALL], allow_short=False)
    assert o.side == "sell"  # closes the call, opens nothing


def test_a_contract_near_expiry_is_rolled():
    [close, open_] = plan(0.5, [HELD_CALL], today=date(2027, 1, 10))  # 5 DTE < roll 7
    assert close.side == "sell" and open_.side == "buy"
    assert "roll" in close.reason


@pytest.mark.parametrize("reverse", [False, True])
def test_two_held_calls_collapse_into_the_furthest_dated(reverse):
    # A roll whose close expired unfilled leaves the old and the new call held.
    # The target is one position: keep the later expiry, resize it, close the rest.
    old = {"symbol": "AAPL270115C00210000", "qty": 2.0, "avg_price": 2.0}   # 28 DTE
    new = {"symbol": "AAPL270219C00210000", "qty": 3.0, "avg_price": 4.0}   # 63 DTE
    held = [new, old] if reverse else [old, new]
    orders = plan(0.5, held)
    # 0.5 × 1,000 / (4.2 × 100) → 1 contract wanted of the kept call.
    assert [(o.symbol, o.side, o.qty) for o in orders] == [
        ("AAPL270115C00210000", "sell", 2.0),
        ("AAPL270219C00210000", "sell", 2.0),
    ]
    assert "AAPL270219C00210000" in orders[0].reason


def test_no_target_means_no_orders():
    assert plan(None, [HELD_CALL]) == []


# ─── Risk: long premium only ──────────────────────────────────────────────────

def test_writing_an_option_is_refused():
    d = evaluate("sell", 1, 2.0, {}, {"orders": 0, "realized_pnl": 0.0},
                 held_qty=0.0, allow_short=True, instrument="option")
    assert not d.allowed and "writing options" in d.reason


def test_closing_a_long_option_passes():
    d = evaluate("sell", 2, 2.0, {}, {}, held_qty=2.0, instrument="option")
    assert d.allowed


def test_option_notional_uses_the_multiplier():
    d = evaluate("buy", 5, 2.5, {"max_position_value": 1_000.0}, {"orders": 0, "realized_pnl": 0.0},
                 held_qty=0.0, multiplier=100, instrument="option")
    assert not d.allowed and "1,250.00" in d.reason


# ─── End to end through the tick ──────────────────────────────────────────────

pytest.importorskip("backtesting_py")

from api import strategy_registry as sr  # noqa: E402
from api.tests.test_trading import make_candles, write_csv  # noqa: E402

FOLLOW = """
    from api.sdk import Strategy

    class Follow(Strategy):
        allow_short = True
        def next(self, bar):
            return max(-1.0, min(1.0, bar.close / 200 - 0.5))
"""


@pytest.fixture()
def env(monkeypatch, tmp_path):
    data = tmp_path / "datasets"
    data.mkdir()
    write_csv(data / "AAPL.csv", make_candles([200.0] * 40))  # 200/200 - 0.5 → target +0.5
    monkeypatch.setenv("RUSTY_FINANCE_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("RUSTY_FINANCE_DATA_DIR", str(data))
    strategies = tmp_path / "strategies"
    strategies.mkdir()
    (strategies / "follow.py").write_text(textwrap.dedent(FOLLOW))
    with sr.use_registry(sr.Registry(strategies)):
        yield data


class OptionsVenue:
    """A DryRunBroker that also serves an option chain, like Alpaca paper."""

    def __new__(cls, chain, today=TODAY):
        from api.broker import DryRunBroker

        class _Venue(DryRunBroker):
            async def option_chain(self, underlying, right, exp_gte, exp_lte):
                assert underlying == "AAPL"
                return {s: q for s, q in chain.items() if options.parse_occ(s).right == right}

        v = _Venue()
        v.today = today
        return v


def options_item(**leg):
    return {"dataset": "AAPL.csv", "strategy": {"type": "py:follow"},
            "cash_allocation": 1_000.0, "allow_short": True,
            "options": {"moneyness_pct": 0.05, **leg}}


def tick(venue, items, monkeypatch=None):
    from api import trading

    return asyncio.run(trading.run_tick("p", trading.resolve_items(items), venue))


def test_a_tick_buys_calls_and_books_contracts(env, monkeypatch):
    from api import trading

    monkeypatch.setattr(trading, "_today", lambda: TODAY)
    chain = {s.replace("AAPL", "AAPL"): q for s, q in CHAIN.items()}
    out = tick(OptionsVenue(chain), [options_item()])
    r = out["results"][0]
    assert r["instrument"] == "option" and r["target"] == 0.5
    [o] = r["orders"]
    assert (o["symbol"], o["side"], o["qty"]) == ("AAPL270115C00210000", "buy", 2.0)
    assert o["status"] == "filled"
    [pos] = out["positions"]
    assert (pos["symbol"], pos["qty"]) == ("AAPL270115C00210000", 2.0)


def test_closing_options_realizes_pnl_with_the_multiplier(env, monkeypatch, tmp_path):
    from api import trading

    monkeypatch.setattr(trading, "_today", lambda: TODAY)
    venue = OptionsVenue(CHAIN)
    tick(venue, [options_item()])  # 2 calls at 2.1
    write_csv(env / "AAPL.csv", make_candles([200.0] * 40 + [100.0]))  # target 0 → close
    richer = {**CHAIN, "AAPL270115C00210000": quote(3.0, 3.2)}
    venue2 = OptionsVenue(richer)
    venue2._positions = venue._positions
    r = tick(venue2, [options_item()])["results"][0]
    [o] = r["orders"]
    assert o["side"] == "sell"
    assert o["realized_pnl"] == pytest.approx((3.1 - 2.1) * 2 * 100)


def test_a_working_option_order_blocks_the_next_options_tick(env, monkeypatch):
    """A limit at mid can sit unfilled all day. Until the venue finishes with
    it, a second tick must not buy the same calls again: open orders on any of
    the underlying's contracts block the options item."""
    from api import trading
    from api.broker import BrokerOrder

    monkeypatch.setattr(trading, "_today", lambda: TODAY)
    venue = OptionsVenue(CHAIN)

    async def accept_only(intent):
        order = BrokerOrder(f"lmt-{intent.client_order_id}", "accepted")
        venue._orders[order.broker_order_id] = order
        return order

    venue.submit = accept_only
    tick(venue, [options_item()])
    r = tick(venue, [options_item()])["results"][0]

    assert r["orders"] == []
    assert "still working" in r["skipped"]
    assert len(asyncio.run(db_open_orders())) == 1


async def db_open_orders():
    import api.db as db

    return await db.list_open_orders("p")


def test_options_need_a_venue_that_prices_them(env):
    from api.broker import DryRunBroker

    r = tick(DryRunBroker(), [options_item()])["results"][0]
    assert r["orders"] == [] and "option chain" in r["skipped"]


def test_plan_items_accept_an_options_leg(env, monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from api.main import app

    with TestClient(app) as c:
        ok = c.post("/trade/plans", json={"plan_id": "o", "items": [options_item()]})
        assert ok.status_code == 200, ok.text
        stored = c.get("/trade/plans").json()["plans"][0]["items"][0]
        assert stored["options"]["moneyness_pct"] == 0.05
        bad = c.post("/trade/plans", json={"plan_id": "o", "items": [options_item(dte_min=50, dte_max=10)]})
        assert bad.status_code == 422
        crypto = c.post("/trade/plans", json={"plan_id": "c", "items": [
            {**options_item(), "dataset": "BTC-USD.csv"}]})
        assert crypto.status_code in (404, 422)
