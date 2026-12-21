"""The Python strategy SDK: params, the bar loop, and the streaming indicators.

Indicator definitions follow the Rust engine's, so a strategy ported from a
built-in behaves the same: EMA seeded with the SMA of its first `n` values,
Wilder-smoothed RSI seeded with a simple average, population standard deviation.
"""

import math

import pytest

from api.sdk import Bar, Param, Strategy, ind


# ─── Param ────────────────────────────────────────────────────────────────────

def test_int_param_accepts_whole_floats_and_rejects_fractions():
    p = Param(int, 10, min=2)
    assert p.coerce(5.0) == 5 and isinstance(p.coerce(5.0), int)
    with pytest.raises(ValueError, match="integer"):
        p.coerce(5.5)
    with pytest.raises(ValueError, match=">= 2"):
        p.coerce(1)


def test_bool_is_not_an_int():
    with pytest.raises(ValueError):
        Param(int, 1).coerce(True)


def test_float_param_bounds():
    p = Param(float, 2.0, min=0.5, max=5.0)
    assert p.coerce(3) == 3.0
    with pytest.raises(ValueError, match="<= 5"):
        p.coerce(6)


def test_choice_param():
    p = Param("choice", "sma", choices=["sma", "ema"])
    assert p.coerce("ema") == "ema"
    with pytest.raises(ValueError, match="one of"):
        p.coerce("wma")


def test_param_metadata_matches_the_ui_schema():
    meta = Param(int, 10, min=2, max=50, step=1, description="Fast window").to_meta("fast")
    assert meta == {
        "name": "fast", "type": "integer", "default": 10, "min": 2, "max": 50,
        "step": 1, "description": "Fast window",
    }
    choice = Param("choice", "a", choices=["a", "b"]).to_meta("mode")
    assert choice["type"] == "choice" and choice["choices"] == ["a", "b"]


def test_a_default_outside_its_own_bounds_is_a_definition_error():
    with pytest.raises(ValueError):
        Param(int, 1, min=2)


# ─── Strategy ─────────────────────────────────────────────────────────────────

class Echo(Strategy):
    """Returns whatever target the test queues, recording what it saw."""

    params = {"n": Param(int, 3, min=1)}
    lookback = 3

    def on_start(self):
        self.queue = []
        self.seen = []

    def next(self, bar):
        self.seen.append((bar.date, len(self.history), self.position))
        self.plot("close", bar.close)
        return self.queue.pop(0) if self.queue else None


def feed(s, closes, start=1):
    out = []
    for i, c in enumerate(closes, start=start):
        out.append(s._on_bar(f"2024-01-{i:02d}", c, c, c, c, 100))
    return out


def test_params_fill_defaults_and_validate():
    assert Echo().p.n == 3
    assert Echo(n=7).p.n == 7
    with pytest.raises(ValueError, match="unknown parameter"):
        Echo(m=1)
    with pytest.raises(ValueError, match=">= 1"):
        Echo(n=0)


def test_check_params_hook_rejects_inconsistent_combos():
    class Cross(Strategy):
        params = {"fast": Param(int, 5), "slow": Param(int, 20)}

        @classmethod
        def check_params(cls, p):
            if p.fast >= p.slow:
                raise ValueError("fast must be < slow")

        def next(self, bar):
            return None

    with pytest.raises(ValueError, match="fast must be < slow"):
        Cross(fast=30)


def test_history_is_bounded_by_lookback_and_never_sees_ahead():
    s = Echo()
    feed(s, [1, 2, 3, 4, 5])
    assert [n for _, n, _ in s.seen] == [1, 2, 3, 3, 3]
    assert list(s.history.close) == [3, 4, 5]
    assert s.history[-1].close == 5
    assert isinstance(s.history[-1], Bar)


def test_none_keeps_the_previous_target_and_position_tracks_it():
    s = Echo()
    s.queue = [0.5, None, -0.0]
    assert feed(s, [1, 2, 3]) == [0.5, None, 0.0]
    assert [p for _, _, p in s.seen] == [0.0, 0.5, 0.5]
    assert s.position == 0.0


def test_a_short_target_without_allow_short_is_an_error_not_a_silent_flat():
    s = Echo()
    s.queue = [-0.5]
    with pytest.raises(ValueError, match="allow_short"):
        feed(s, [1])


def test_out_of_range_and_non_numeric_targets_are_errors():
    for bad in (1.5, float("nan"), "1", True):
        s = Echo()
        s.queue = [bad]
        with pytest.raises((ValueError, TypeError)):
            feed(s, [1])


def test_plot_series_are_dated_and_serializable():
    import json

    s = Echo()
    feed(s, [10, 11])
    plots = json.loads(s._plots_json())
    assert plots == {"close": [{"date": "2024-01-01", "value": 10.0},
                               {"date": "2024-01-02", "value": 11.0}]}


def test_non_finite_plot_values_become_gaps():
    import json

    class P(Strategy):
        def next(self, bar):
            self.plot("x", float("nan"))
            self.plot("y", None)

    s = P()
    feed(s, [1])
    assert json.loads(s._plots_json()) == {"x": [], "y": []}


# ─── Indicators ───────────────────────────────────────────────────────────────

def run(indicator, xs):
    return [indicator.update(x) for x in xs]


def test_sma_warms_up_then_averages():
    assert run(ind.SMA(3), [1, 2, 3, 4, 5]) == [None, None, 2.0, 3.0, 4.0]


def test_ema_seeds_with_the_sma_of_its_first_n_values():
    out = run(ind.EMA(3), [1, 2, 3, 4])
    assert out[:2] == [None, None]
    assert out[2] == 2.0
    assert out[3] == pytest.approx(0.5 * 4 + 0.5 * 2.0)


def test_rsi_matches_a_wilder_reference():
    closes = [44.34, 44.09, 44.15, 43.61, 44.33, 44.83, 45.10, 45.42, 45.84,
              46.08, 45.89, 46.03, 45.61, 46.28, 46.28, 46.00, 46.03, 46.41]
    period = 14
    out = run(ind.RSI(period), closes)
    assert all(v is None for v in out[:period])

    # Independent reference.
    gains, losses = [], []
    for a, b in zip(closes, closes[1:]):
        d = b - a
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
    ag, al = sum(gains[:period]) / period, sum(losses[:period]) / period
    ref = [100 - 100 / (1 + ag / al)]
    for g, l in zip(gains[period:], losses[period:]):
        ag = (ag * (period - 1) + g) / period
        al = (al * (period - 1) + l) / period
        ref.append(100 - 100 / (1 + ag / al))
    assert out[period:] == pytest.approx(ref)


def test_rsi_edges_follow_the_engine():
    assert run(ind.RSI(2), [1, 1, 1])[-1] == 50.0
    assert run(ind.RSI(2), [1, 2, 3])[-1] == 100.0


def test_stddev_is_population():
    out = run(ind.StdDev(4), [2, 4, 4, 4, 5, 5, 7, 9])
    assert out[-1] == pytest.approx(math.sqrt(sum((x - 6.5) ** 2 for x in [5, 5, 7, 9]) / 4))


def test_bollinger_returns_mid_upper_lower():
    out = run(ind.Bollinger(3, 2.0), [1, 2, 3])
    assert out[:2] == [None, None]
    mid, upper, lower = out[2]
    sd = math.sqrt(2 / 3)
    assert (mid, upper, lower) == pytest.approx((2.0, 2.0 + 2 * sd, 2.0 - 2 * sd))


def test_macd_line_signal_hist():
    m = ind.MACD(2, 3, 2)
    out = run(m, [1, 2, 3, 4, 5, 6])
    first = next(i for i, v in enumerate(out) if v is not None)
    line, signal, hist = out[-1]
    assert hist == pytest.approx(line - signal)
    assert first == 3  # slow seeds on bar 3, signal needs 2 MACD values


def test_atr_uses_true_range():
    a = ind.ATR(2)
    assert a.update(10, 8, 9) is None   # (high, low, close); no prior close
    v1 = a.update(12, 9, 11)            # TR = max(3, |12-9|, |9-9|) = 3
    assert v1 is None
    v2 = a.update(11, 10, 10)           # TR = max(1, 0, 1) = 1 → seed (3+1)/2
    assert v2 == 2.0
    v3 = a.update(15, 10, 14)           # TR = 5 → Wilder (2*1 + 5)/2
    assert v3 == 3.5


def test_highest_and_lowest_over_a_window():
    assert run(ind.Highest(3), [1, 5, 2, 3, 1]) == [None, None, 5, 5, 3]
    assert run(ind.Lowest(3), [4, 5, 2, 3, 6]) == [None, None, 2, 2, 2]


def test_indicators_expose_their_latest_value():
    s = ind.SMA(2)
    assert s.value is None
    s.update(1)
    s.update(3)
    assert s.value == 2.0 and s.ready


def test_a_malformed_csv_passed_to_backtest_is_an_error_not_an_empty_run(tmp_path):
    """The SDK read a user's CSV leniently, so a broken file became an empty
    dataset and the backtest ran on nothing instead of saying why."""
    from api.sdk import backtest

    path = tmp_path / "mine.csv"
    path.write_text("Date,Open,High,Low,Close,Volume\n2024-01-02,1,1,oops,1,10\n")
    with pytest.raises(ValueError, match=r"mine\.csv line 2"):
        backtest("ma_sma", path, short_window=2, long_window=3)
