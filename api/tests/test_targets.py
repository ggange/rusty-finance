"""Target positions in the live loop: signed fills, sizing, and risk.

Built-in strategies emit buy/sell events; Python strategies emit a standing
target in [-1, 1]. The live loop turns either into an order against the
current holding, in whole lots for equities and the venue's increment for
crypto, the same rounding the backtest engine uses.
"""

import pytest

from api.broker import fold_fill
from api.risk import evaluate
from api.trading import decide

# ─── fold_fill: one signed position fold for ledger, venue and PnL ────────────


def test_buying_from_flat_opens_at_the_fill_price():
    assert fold_fill(0.0, 0.0, "buy", 10, 100.0) == (10.0, 100.0, None)


def test_adding_averages_the_basis():
    qty, avg, pnl = fold_fill(10.0, 100.0, "buy", 10, 200.0)
    assert (qty, avg, pnl) == (20.0, 150.0, None)


def test_a_partial_sell_realizes_against_the_basis():
    qty, avg, pnl = fold_fill(10.0, 100.0, "sell", 4, 120.0)
    assert (qty, avg) == (6.0, 100.0) and pnl == pytest.approx(80.0)


def test_selling_from_flat_opens_a_short():
    assert fold_fill(0.0, 0.0, "sell", 5, 50.0) == (-5.0, 50.0, None)


def test_covering_a_short_realizes_the_inverse_pnl():
    qty, avg, pnl = fold_fill(-5.0, 50.0, "buy", 5, 40.0)
    assert (qty, avg) == (0.0, 0.0) and pnl == pytest.approx(50.0)


def test_a_fill_through_zero_closes_then_reopens_at_the_fill_price():
    qty, avg, pnl = fold_fill(10.0, 100.0, "sell", 15, 110.0)
    assert qty == -5.0 and avg == 110.0 and pnl == pytest.approx(100.0)


def test_a_zero_fill_changes_nothing():
    assert fold_fill(3.0, 10.0, "sell", 0, 99.0) == (3.0, 10.0, None)


# ─── decide: events and targets ───────────────────────────────────────────────


def test_builtin_buy_sizes_in_whole_shares_like_the_backtest():
    intent = decide("buy", None, 30.0, 1_000.0, "AAPL", "s")
    assert intent.qty == 33.0  # 1000 / 30 = 33.3 → 33, as the engine floors


def test_builtin_buy_in_crypto_sizes_to_the_increment():
    intent = decide("buy", None, 60_000.0, 1_000.0, "BTC/USD", "s", lot=1e-8)
    assert intent.qty == pytest.approx(0.01666666, abs=1e-12)


def test_builtin_buy_too_small_for_one_share_is_a_no_op():
    assert decide("buy", None, 500.0, 100.0, "X", "s") is None


def test_target_from_flat_buys_the_fraction_of_the_allocation():
    intent = decide("target", None, 10.0, 1_000.0, "X", "s", target=0.5)
    assert (intent.side, intent.qty) == ("buy", 50.0)
    assert "target +0.50" in intent.reason


def test_target_trims_an_overweight_holding():
    intent = decide("target", {"qty": 80.0}, 10.0, 1_000.0, "X", "s", target=0.5)
    assert (intent.side, intent.qty) == ("sell", 30.0)


def test_target_inside_the_band_does_not_trade():
    # 52 held vs 50 wanted is $20 on a $1000 allocation: under a 5% band.
    assert decide("target", {"qty": 52.0}, 10.0, 1_000.0, "X", "s", target=0.5, band=0.05) is None
    assert decide("target", {"qty": 60.0}, 10.0, 1_000.0, "X", "s", target=0.5, band=0.05) is not None


def test_no_standing_target_means_no_order():
    assert decide("target", {"qty": 5.0}, 10.0, 1_000.0, "X", "s", target=None) is None


def test_a_short_target_opens_a_short_when_permitted():
    intent = decide("target", None, 10.0, 1_000.0, "X", "s", target=-1.0, allow_short=True)
    assert (intent.side, intent.qty) == ("sell", 100.0)


def test_a_short_target_without_permission_goes_flat_and_says_why():
    intent = decide("target", {"qty": 40.0}, 10.0, 1_000.0, "X", "s", target=-1.0, allow_short=False)
    assert (intent.side, intent.qty) == ("sell", 40.0)
    assert "short" in intent.reason and "flat" in intent.reason


def test_a_flip_is_one_order_through_zero():
    intent = decide("target", {"qty": 100.0}, 10.0, 1_000.0, "X", "s", target=-0.5, allow_short=True)
    assert (intent.side, intent.qty) == ("sell", 150.0)


def test_target_rebalance_rounds_the_order_to_the_lot():
    intent = decide("target", {"qty": 0.123456789}, 100.0, 1_000.0, "BTC/USD", "s",
                    target=1.0, lot=1e-8)
    # The *order* rounds toward zero, so a rebalance never buys past the target.
    assert intent.qty == pytest.approx(9.87654321, abs=1e-12)


# ─── risk.evaluate: risk-reducing orders always pass ──────────────────────────

LIMITS = {"max_position_value": 1_000.0, "max_daily_loss": 100.0, "max_daily_orders": 1}
SPENT = {"orders": 5, "realized_pnl": -500.0}  # every entry limit is already hit


def test_reducing_a_long_passes_every_limit():
    d = evaluate("sell", 5, 100.0, LIMITS, SPENT, held_qty=10.0)
    assert d.allowed


def test_covering_a_short_passes_every_limit():
    d = evaluate("buy", 5, 100.0, LIMITS, SPENT, held_qty=-10.0, allow_short=True)
    assert d.allowed


def test_a_sell_that_opens_a_short_is_an_entry():
    d = evaluate("sell", 15, 10.0, LIMITS, SPENT, held_qty=10.0, allow_short=True)
    assert not d.allowed  # the order budget is spent; the short leg adds risk


def test_a_short_is_refused_unless_permitted():
    d = evaluate("sell", 15, 10.0, LIMITS, {"orders": 0, "realized_pnl": 0.0}, held_qty=10.0)
    assert not d.allowed and "short" in d.reason


def test_position_cap_measures_the_position_after_the_trade():
    stats = {"orders": 0, "realized_pnl": 0.0}
    # Holding $900, buying $200 more: the order is small, the position is not.
    d = evaluate("buy", 2, 100.0, LIMITS, stats, held_qty=9.0)
    assert not d.allowed and "1,100.00" in d.reason
    # A short is capped by its absolute size.
    d = evaluate("sell", 11, 100.0, LIMITS, stats, held_qty=0.0, allow_short=True)
    assert not d.allowed


def test_the_kill_switch_still_blocks_reducing_orders():
    d = evaluate("sell", 5, 100.0, LIMITS, SPENT, kill_switch={"engaged": True}, held_qty=10.0)
    assert not d.allowed


def test_legacy_callers_keep_the_old_semantics():
    # No held_qty: a sell is an exit, a buy's notional is the order's.
    assert evaluate("sell", 5, 100.0, LIMITS, SPENT).allowed
    assert not evaluate("buy", 11, 100.0, LIMITS, {"orders": 0, "realized_pnl": 0.0}).allowed
