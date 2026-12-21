"""Run strategies from a notebook or script, without the server.

    from api.sdk import backtest, sweep, walkforward
    from strategies.examples.sma_cross import SmaCross

    r = backtest(SmaCross, "AAPL.csv", fast=10, slow=30)
    r["metrics"]["sharpe_ratio"], r["metrics"]["uncertainty"]["sharpe_ratio"]

    s = sweep(SmaCross, "AAPL.csv", {"fast": range(5, 30, 5), "slow": [50, 100]})
    s["selection"]["deflated_sharpe"]

The results are the same dicts the API returns: the same engine, costs,
bootstrap intervals and deflated Sharpe.

`strategy` is a Strategy subclass, a registry key ("py:mine", "rsi"), or a
built-in spec dict ({"type": "rsi", "period": 14}). `data` is a dataset name
("AAPL.csv"), a path to a CSV, or a list of candle dicts.
"""

from __future__ import annotations

import inspect
import itertools
import json
from pathlib import Path
from typing import Any, Iterable, Optional, Union

from api.sdk.base import Strategy

Data = Union[str, Path, list]
StrategyRef = Union[type, str, dict]


def _bt():
    try:
        import backtesting_py
    except ImportError as e:  # pragma: no cover
        raise RuntimeError(
            "the Rust engine isn't installed; run `make setup` (or "
            "`cd backtesting-py && maturin develop`)"
        ) from e
    import api.strategy_registry  # noqa: F401 — registers the resolver
    return backtesting_py


def _key(strategy: StrategyRef) -> tuple[str, dict]:
    """(type key, fixed params) for any strategy reference."""
    from api import strategy_registry as reg

    if inspect.isclass(strategy) and issubclass(strategy, Strategy):
        return reg.get_registry().register(strategy), {}
    if isinstance(strategy, dict):
        spec = dict(strategy)
        return spec.pop("type"), spec
    if isinstance(strategy, str):
        if reg.is_python_key(strategy):
            reg.get_registry().refresh()  # pick up a file saved since the last scan
        return strategy, {}
    raise TypeError(f"strategy must be a Strategy subclass, key or spec dict, got {strategy!r}")


def _spec(key: str, params: dict) -> dict:
    from api import strategy_registry as reg

    if reg.is_python_key(key):
        cls = reg.get_registry().get(key)
        return {"type": key, **cls.validate_params(params)}
    return {"type": key, **params}


def _candles(data: Data) -> tuple[list[dict], Optional[str]]:
    """(candles, dataset name or None)."""
    if isinstance(data, list):
        return data, None
    from api import marketdata
    from api.datasets import load_dataset

    p = Path(data)
    if p.suffix == ".csv" and p.parent != Path(".") and p.exists():
        # Strict: a broken file of the author's is an error naming the line,
        # not a silently empty backtest.
        return marketdata.parse_csv(p), p.name
    return load_dataset(str(data)), str(data)


def _asset_class(dataset: Optional[str], asset_class: Optional[str]) -> str:
    if asset_class:
        return asset_class
    if dataset:
        from api.assets import asset_for

        return asset_for(dataset).asset_class
    return "equity"


def _check_asset_class(key: str, asset_class: str) -> None:
    from api import strategy_registry as reg

    if reg.is_python_key(key):
        allowed = reg.get_registry().get(key).asset_classes
        if asset_class not in allowed:
            raise ValueError(f"{key} runs on {sorted(allowed)}, not {asset_class}")


def backtest(
    strategy: StrategyRef,
    data: Data,
    *,
    initial_cash: float = 10_000.0,
    commission: float = 0.0,
    slippage_pct: float = 0.0,
    fill_timing: str = "next_open",
    asset_class: Optional[str] = None,
    uncertainty: Optional[dict] = None,
    **params: Any,
) -> dict:
    """Backtest one parameter set. Returns the API's /backtest result."""
    bt = _bt()
    key, fixed = _key(strategy)
    candles, dataset = _candles(data)
    ac = _asset_class(dataset, asset_class)
    _check_asset_class(key, ac)
    raw = bt.run(
        json.dumps(_spec(key, {**fixed, **params})),
        json.dumps(candles),
        initial_cash, commission, slippage_pct, fill_timing,
        json.dumps(uncertainty) if uncertainty is not None else None,
        ac,
    )
    return json.loads(raw)


def expand_grid(key: str, grid: dict[str, Iterable], fixed: Optional[dict] = None) -> list[dict]:
    """The Cartesian product of `grid`, minus combinations the strategy rejects."""
    names = list(grid)
    specs = []
    for combo in itertools.product(*(list(grid[n]) for n in names)):
        try:
            specs.append(_spec(key, {**(fixed or {}), **dict(zip(names, combo))}))
        except ValueError:
            continue
    return specs


def sweep(
    strategy: StrategyRef,
    data: Data,
    grid: dict[str, Iterable],
    *,
    initial_cash: float = 10_000.0,
    commission: float = 0.0,
    slippage_pct: float = 0.0,
    fill_timing: str = "next_open",
    asset_class: Optional[str] = None,
    deflation: Optional[dict] = None,
) -> dict:
    """Run every combination in `grid`. Returns `{results, selection}`."""
    bt = _bt()
    key, fixed = _key(strategy)
    candles, dataset = _candles(data)
    ac = _asset_class(dataset, asset_class)
    _check_asset_class(key, ac)
    specs = expand_grid(key, grid, fixed)
    if not specs:
        raise ValueError("no valid parameter combinations in the grid")
    raw = bt.run_sweep(
        json.dumps(specs), json.dumps(candles),
        initial_cash, commission, slippage_pct, fill_timing,
        json.dumps(deflation) if deflation is not None else None,
        ac,
    )
    return json.loads(raw)


def walkforward(
    strategy: StrategyRef,
    data: Data,
    grid: dict[str, Iterable],
    *,
    n_windows: int = 5,
    train_frac: float = 0.7,
    metric: str = "sharpe_ratio",
    initial_cash: float = 10_000.0,
    commission: float = 0.0,
    slippage_pct: float = 0.0,
    fill_timing: str = "next_open",
    asset_class: Optional[str] = None,
    uncertainty: Optional[dict] = None,
) -> dict:
    """Pick the best combination on each fold's train slice; score it out of sample."""
    bt = _bt()
    key, fixed = _key(strategy)
    candles, dataset = _candles(data)
    ac = _asset_class(dataset, asset_class)
    _check_asset_class(key, ac)
    specs = expand_grid(key, grid, fixed)
    if not specs:
        raise ValueError("no valid parameter combinations in the grid")
    raw = bt.run_walk_forward(
        json.dumps(specs), json.dumps(candles), n_windows, train_frac, metric,
        initial_cash, commission, slippage_pct, fill_timing,
        json.dumps(uncertainty) if uncertainty is not None else None,
        ac,
    )
    return json.loads(raw)
