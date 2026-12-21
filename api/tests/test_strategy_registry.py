"""Python plugin strategies: discovery, reload, and the Rust bridge.

The bridge tests run real Python strategies inside the Rust engine through the
bindings, the same path the API uses.
"""

import json
import os
import textwrap
import time
from pathlib import Path

import pytest

bt = pytest.importorskip("backtesting_py")

from api import strategy_registry as sr
from api.sdk import Param, Strategy, backtest, sweep, walkforward

REPO = Path(__file__).resolve().parents[2]
AAPL = REPO / "data" / "datasets" / "AAPL.csv"


def write(path: Path, src: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(src))
    return path


GOOD = """
    from api.sdk import Strategy, Param

    class AlwaysLong(Strategy):
        name = "Always long"
        params = {"level": Param(float, 1.0, min=0.0, max=1.0)}
        def next(self, bar):
            return self.p.level
"""


@pytest.fixture
def reg(tmp_path):
    r = sr.Registry(tmp_path)
    with sr.use_registry(r):
        yield r


# ─── Discovery ────────────────────────────────────────────────────────────────

def test_files_become_keyed_strategies_and_templates_are_skipped(reg, tmp_path):
    write(tmp_path / "long.py", GOOD)
    write(tmp_path / "_template.py", GOOD)
    write(tmp_path / "examples" / "ex.py", GOOD)
    keys = [m["type"] for m in sr.list_strategies() if m["source"] == "python"]
    assert keys == ["py:examples.ex", "py:long"]


def test_metadata_comes_from_the_class(reg, tmp_path):
    write(tmp_path / "long.py", GOOD)
    meta = next(m for m in sr.list_strategies() if m["type"] == "py:long")
    assert meta["name"] == "Always long"
    assert meta["params"] == [{"name": "level", "type": "number", "default": 1.0, "min": 0.0, "max": 1.0}]
    assert meta["error"] is None and meta["asset_classes"] == ["crypto", "equity"]


def test_builtins_are_listed_first_with_their_source(reg):
    metas = sr.list_strategies()
    assert metas[0]["type"] == "ma_ema" and metas[0]["source"] == "builtin"


def test_a_broken_file_is_listed_with_its_traceback_not_raised(reg, tmp_path):
    write(tmp_path / "broken.py", "import nonexistent_module_xyz\n")
    write(tmp_path / "long.py", GOOD)
    metas = {m["type"]: m for m in sr.list_strategies()}
    assert "nonexistent_module_xyz" in metas["py:broken"]["error"]
    assert metas["py:long"]["error"] is None


def test_a_file_without_a_strategy_says_so(reg, tmp_path):
    write(tmp_path / "empty.py", "x = 1\n")
    meta = next(m for m in sr.list_strategies() if m["type"] == "py:empty")
    assert "no Strategy subclass" in meta["error"]


def test_several_classes_in_one_file_each_get_a_key(reg, tmp_path):
    write(tmp_path / "multi.py", GOOD + """
    class AlwaysFlat(Strategy):
        def next(self, bar):
            return 0.0
    """)
    keys = sorted(m["type"] for m in sr.list_strategies() if m["source"] == "python")
    assert keys == ["py:multi.AlwaysFlat", "py:multi.AlwaysLong"]


def test_editing_a_file_reloads_it_without_a_restart(reg, tmp_path):
    f = write(tmp_path / "long.py", GOOD)
    assert sr.validate_params("py:long", {}) == {"level": 1.0}
    write(f, GOOD.replace("Param(float, 1.0", "Param(float, 0.5"))
    st = f.stat()
    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))  # coarse-mtime filesystems
    assert sr.validate_params("py:long", {}) == {"level": 0.5}


def test_a_deleted_file_disappears(reg, tmp_path):
    f = write(tmp_path / "long.py", GOOD)
    sr.list_strategies()
    f.unlink()
    assert not [m for m in sr.list_strategies() if m["type"] == "py:long"]


def test_validate_params_reports_unknown_and_broken_strategies(reg, tmp_path):
    write(tmp_path / "broken.py", "raise RuntimeError('boom at import')\n")
    with pytest.raises(ValueError, match="unknown strategy"):
        sr.validate_params("py:nope", {})
    with pytest.raises(ValueError, match="boom at import"):
        sr.validate_params("py:broken", {})


# ─── Bridge: Python strategies in the Rust engine ─────────────────────────────

def candles():
    from api.marketdata import read_csv
    return read_csv(AAPL)


def test_python_sma_cross_reproduces_builtin_ma_sma_bar_for_bar():
    reg = sr.Registry(REPO / "strategies")
    with sr.use_registry(reg):
        cs = json.dumps(candles())
        for fast, slow in [(5, 20), (10, 50), (3, 8)]:
            native = json.loads(bt.run(json.dumps({"type": "ma_sma", "short_window": fast, "long_window": slow}),
                                       cs, 10_000.0, 1.0, 0.0005, "next_open", None))
            python = json.loads(bt.run(json.dumps({"type": "py:examples.sma_cross", "fast": fast, "slow": slow}),
                                       cs, 10_000.0, 1.0, 0.0005, "next_open", None))
            assert len(native["trades"]) > 2
            assert python["trades"] == native["trades"], (fast, slow)
            assert python["equity_curve"] == native["equity_curve"]
            assert python["metrics"] == native["metrics"]


def test_a_strategy_exception_surfaces_with_its_traceback(reg):
    class Boom(Strategy):
        def next(self, bar):
            if bar.date >= "2020-03-01":
                raise ZeroDivisionError("my bug")
            return 1.0

    with pytest.raises(bt.StrategyError, match="my bug") as info:
        backtest(Boom, candles())
    cause = info.value.__cause__
    assert isinstance(cause, ZeroDivisionError)
    assert cause.__traceback__ is not None


def test_a_short_target_without_permission_fails_the_run(reg):
    class Shorty(Strategy):
        def next(self, bar):
            return -1.0

    with pytest.raises(bt.StrategyError, match="allow_short"):
        backtest(Shorty, candles())


def test_returning_the_same_target_every_bar_rebalances_unless_banded(reg):
    class Constant(Strategy):
        def next(self, bar):
            return 0.5

    class Banded(Constant):
        rebalance_band = 0.05

    churn = backtest(Constant, candles()[:60])["trades"]
    calm = backtest(Banded, candles()[:60])["trades"]
    assert len(calm) < len(churn)
    assert len(calm) >= 1


@pytest.mark.parametrize("band", ["0.05", float("nan"), -0.1])
def test_a_band_that_is_not_a_fraction_is_an_error_not_zero(reg, band):
    class Misbanded(Strategy):
        rebalance_band = band

        def next(self, bar):
            return 0.5

    with pytest.raises(bt.StrategyError, match="rebalance_band"):
        backtest(Misbanded, candles()[:60])


def test_an_integer_band_is_accepted(reg):
    class Unbanded(Strategy):
        rebalance_band = 0

        def next(self, bar):
            return 0.5

    assert backtest(Unbanded, candles()[:60])["trades"]


def test_run_returns_plots_and_exposure(reg):
    class Half(Strategy):
        def next(self, bar):
            self.plot("close_x2", bar.close * 2)
            return 0.5

    r = backtest(Half, candles()[:50])
    assert len(r["plots"]["close_x2"]) == 50
    assert len(r["exposure"]) == 50
    # Target 0.5 holds about half of NAV in whole shares (marked at the close,
    # after a next-open fill, so it drifts a little either way).
    assert 0.4 < r["exposure"][-1]["exposure"] < 0.6


def test_python_strategies_short_and_flip(reg):
    class Flip(Strategy):
        allow_short = True
        def next(self, bar):
            # None between changes: returning the same target every bar would
            # rebalance to it every bar.
            n = len(self.history)
            return -1.0 if n == 1 else 1.0 if n == 30 else None

    r = backtest(Flip, candles()[:60])
    actions = [(t["action"], t["pnl"] is not None) for t in r["trades"]]
    # Short open, then the flip: a closing buy with PnL and an opening buy.
    assert actions[:3] == [("Sell", False), ("Buy", True), ("Buy", False)]
    assert r["exposure"][10]["exposure"] < 0 < r["exposure"][-1]["exposure"]


def test_crypto_runs_fractional_and_long_only(reg):
    class Long(Strategy):
        def next(self, bar):
            return 1.0

    cs = [dict(c, close=c["close"] * 500, open=c["open"] * 500) for c in candles()[:30]]
    r = backtest(Long, cs, initial_cash=1_000.0, asset_class="crypto")
    qty = r["trades"][0]["qty"]
    assert 0 < qty < 1 and qty != int(qty)


@pytest.fixture
def repo_reg():
    with sr.use_registry(sr.Registry(REPO / "strategies")) as r:
        yield r


def test_a_sweep_of_a_python_strategy_is_deflated(repo_reg):
    r = sweep("py:examples.sma_cross", candles(), {"fast": [3, 5, 10, 20], "slow": [10, 20, 50]})
    # (20, 10) and (20, 20), (10, 10) fail check_params and are skipped.
    assert len(r["results"]) == 9
    assert r["selection"] is not None
    assert r["selection"]["trials"] == 9


def test_sweep_matches_the_builtin_cell_for_cell(repo_reg):
    grid = {"fast": [3, 5], "slow": [20, 50]}
    py = sweep("py:examples.sma_cross", candles(), grid)
    native = sweep("ma_sma", candles(), {"short_window": [3, 5], "long_window": [20, 50]})
    assert [c["metrics"] for c in py["results"]] == [c["metrics"] for c in native["results"]]
    assert py["selection"] == native["selection"]


def test_walk_forward_builds_python_strategies_per_fold(repo_reg):
    r = walkforward("py:examples.sma_cross", candles(), {"fast": [5, 10], "slow": [20, 50]}, n_windows=3)
    assert len(r["folds"]) == 3
    assert all(set(f["best_params"]) == {"fast", "slow"} for f in r["folds"])


def test_a_strategy_error_inside_walk_forward_is_raised(reg):
    class Boom(Strategy):
        params = {"k": Param(int, 1)}
        def next(self, bar):
            raise RuntimeError("fold failure")

    with pytest.raises(bt.StrategyError, match="fold failure"):
        walkforward(Boom, candles(), {"k": [1, 2]}, n_windows=2)


def test_latest_signal_reports_the_standing_target(repo_reg):
    out = json.loads(bt.latest_signal(
        json.dumps({"type": "py:examples.donchian_long_short", "entry": 55, "exit": 20, "target_vol": 0.15}),
        json.dumps(candles()),
    ))
    assert out["signal"] == "target"
    assert out["target"] is None or -1.0 <= out["target"] <= 1.0
    assert out["rebalance_band"] == 0.05


def test_latest_signal_of_a_builtin_is_unchanged():
    out = json.loads(bt.latest_signal(json.dumps({"type": "rsi", "period": 14}), json.dumps(candles())))
    assert out["signal"] in {"buy", "sell", "hold"} and out["target"] is None


def test_the_template_is_a_working_strategy(repo_reg, tmp_path):
    # Copying the template is the documented first step, so it must run.
    src = (REPO / "strategies" / "_template.py").read_text()
    with sr.use_registry(sr.Registry(tmp_path)):
        write(tmp_path / "mine.py", src)
        r = backtest("py:mine", candles())
    assert r["trades"] and "ma" in r["plots"]


def test_the_donchian_example_runs_both_ways(repo_reg):
    r = backtest("py:examples.donchian_long_short", candles())
    exposures = [p["exposure"] for p in r["exposure"]]
    assert min(exposures) < 0 < max(exposures)
