import itertools
import json
import traceback
from contextlib import asynccontextmanager
from typing import Annotated, Literal, Optional, Union

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, PlainSerializer, PlainValidator, TypeAdapter, model_validator
from starlette.concurrency import run_in_threadpool

import api.db as db
from api import assets as asset_registry
from api import strategy_registry
from api.datasets import load_dataset, list_datasets as _list_datasets_impl, candles_to_json

try:
    import backtesting_py as bt
    _ENGINE_AVAILABLE = True
except ImportError:
    _ENGINE_AVAILABLE = False

@asynccontextmanager
async def lifespan(application: FastAPI):
    import logging

    from api import scheduler as sched

    await db.init_db()

    # An unconfigured install is permissive (no limits == unlimited). That is
    # tolerable while the only broker is DryRunBroker, but it must not be the
    # state anything live ever starts in — so say so on every boot.
    if await db.get_limits_row(db.GLOBAL_LIMITS) is None:
        logging.getLogger("api.risk").warning(
            "no global risk limits set — orders are unbounded. "
            "POST /trade/limits before connecting a real broker."
        )
    if (await db.get_kill_switch())["engaged"]:
        logging.getLogger("api.risk").warning(
            "kill switch is ENGAGED — no orders will be submitted."
        )

    # A real venue is built at boot, not on the first tick, so missing or
    # non-paper credentials stop the server here, loudly.
    from api.broker import broker_config, get_broker

    if broker_config()["kind"] == "alpaca_paper":
        venue = get_broker()
        try:
            account = await venue.client.account()
            logging.getLogger("api.broker").info(
                "Alpaca paper account: status=%s buying_power=%s options_level=%s",
                account.get("status"), account.get("buying_power"),
                account.get("options_trading_level"),
            )
        except Exception as e:  # the venue being down must not stop the API
            logging.getLogger("api.broker").error("Alpaca account check failed: %s", e)

    sched.start_scheduler()
    try:
        yield
    finally:
        sched.shutdown_scheduler()
        from api.broker import close_broker

        await close_broker()


app = FastAPI(
    title="Rusty Finance API",
    version="0.3.0",
    description="Backtesting engine powered by a native Rust core.",
    lifespan=lifespan,
)


if _ENGINE_AVAILABLE:

    @app.exception_handler(bt.StrategyError)
    async def _strategy_error(_: Request, exc: Exception) -> JSONResponse:
        """A user strategy raised: hand back its own traceback.

        The engine chains the original exception as `__cause__`, so the
        traceback points at the line in the user's file, not at the bridge.
        """
        cause = exc.__cause__ or exc
        return JSONResponse(status_code=422, content={"detail": {
            "message": str(exc),
            "traceback": "".join(traceback.format_exception(cause)),
        }})


# ─── Candle ───────────────────────────────────────────────────────────────────

class CandleIn(BaseModel):
    date: str
    open: float
    high: float
    low: float
    close: float
    volume: int = 0


# ─── Strategy parameter models (discriminated union) ─────────────────────────

class MAEmaParams(BaseModel):
    type: Literal["ma_ema"] = "ma_ema"
    short_window: int = Field(default=5, gt=0, description="Short EMA period (bars)")
    long_window: int = Field(default=20, gt=0, description="Long EMA period (bars)")

    @model_validator(mode="after")
    def windows_ordered(self) -> "MAEmaParams":
        if self.short_window >= self.long_window:
            raise ValueError("short_window must be less than long_window")
        return self


class MASmaParams(BaseModel):
    type: Literal["ma_sma"] = "ma_sma"
    short_window: int = Field(default=5, gt=0, description="Short SMA period (bars)")
    long_window: int = Field(default=20, gt=0, description="Long SMA period (bars)")

    @model_validator(mode="after")
    def windows_ordered(self) -> "MASmaParams":
        if self.short_window >= self.long_window:
            raise ValueError("short_window must be less than long_window")
        return self


class MAWmaParams(BaseModel):
    type: Literal["ma_wma"] = "ma_wma"
    short_window: int = Field(default=5, gt=0, description="Short WMA period (bars)")
    long_window: int = Field(default=20, gt=0, description="Long WMA period (bars)")

    @model_validator(mode="after")
    def windows_ordered(self) -> "MAWmaParams":
        if self.short_window >= self.long_window:
            raise ValueError("short_window must be less than long_window")
        return self


class RSIParams(BaseModel):
    type: Literal["rsi"] = "rsi"
    period: int = Field(default=14, gt=1, description="RSI look-back period (bars)")


class MACDParams(BaseModel):
    type: Literal["macd"] = "macd"
    fast_period: int = Field(default=12, ge=2, description="Fast EMA period (bars)")
    slow_period: int = Field(default=26, ge=3, description="Slow EMA period (bars)")
    signal_period: int = Field(default=9, ge=2, description="Signal line EMA period (bars)")

    @model_validator(mode="after")
    def periods_ordered(self) -> "MACDParams":
        if self.fast_period >= self.slow_period:
            raise ValueError("fast_period must be less than slow_period")
        return self


class BollingerBandsParams(BaseModel):
    type: Literal["bollinger_bands"] = "bollinger_bands"
    period: int = Field(default=20, ge=2, description="Lookback period (bars)")
    std_dev_mult: float = Field(default=2.0, ge=0.5, le=5.0, description="Band width in standard deviations")


StrategyParams = Annotated[
    Union[MAEmaParams, MASmaParams, MAWmaParams, RSIParams, MACDParams, BollingerBandsParams],
    Field(discriminator="type"),
]


class PythonStrategySpec(BaseModel):
    """A strategy from the strategies folder: `type` is its "py:" key, every
    other field one of its declared params. Validated by the strategy's own
    `Param` declarations, read fresh from its file."""

    model_config = ConfigDict(extra="allow")
    type: str = Field(pattern=r"^py:")

    @model_validator(mode="after")
    def _validate_params(self) -> "PythonStrategySpec":
        coerced = strategy_registry.validate_params(self.type, dict(self.model_extra or {}))
        # Keep the coerced values with defaults filled in, so what's saved and
        # sent to the engine is exactly what ran.
        self.__pydantic_extra__ = coerced
        return self


_BUILTIN_STRATEGY = TypeAdapter(StrategyParams)


def _parse_strategy(value):
    if isinstance(value, BaseModel):
        return value
    if isinstance(value, dict) and strategy_registry.is_python_key(value.get("type")):
        return PythonStrategySpec.model_validate(value)
    return _BUILTIN_STRATEGY.validate_python(value)


# A built-in (discriminated on `type`) or a Python plugin strategy ("py:...").
AnyStrategy = Annotated[
    Union[StrategyParams, PythonStrategySpec],
    PlainValidator(_parse_strategy, json_schema_input_type=Union[StrategyParams, PythonStrategySpec]),
    # Serialized as whichever model it validated to; the default union
    # serializer would try the built-in models against a Python spec first.
    PlainSerializer(lambda v: v.model_dump(mode="json") if isinstance(v, BaseModel) else v),
]

AssetClass = Literal["equity", "crypto"]


# ─── Uncertainty ──────────────────────────────────────────────────────────────

class BootstrapConfigIn(BaseModel):
    """How to bound the reported metrics.

    Every performance figure is a point estimate from one finite sample. A
    stationary bootstrap over the realised return series turns that into an
    interval, preserving the autocorrelation and volatility clustering an IID
    resample would destroy.

    Read the result with its limits in mind: these are *within-sample* intervals.
    They do not correct for choosing parameters by arg-max over a grid, and a
    per-fold interval is not an interval for an average across folds.
    """

    enabled: bool = Field(
        default=True, description="Off returns bare point estimates, as before this existed."
    )
    resamples: int = Field(
        default=1000,
        ge=100,
        le=100_000,
        description="Resamples drawn. 1000 costs single-digit milliseconds on a 5-year series.",
    )
    mean_block: Optional[float] = Field(
        default=None,
        ge=1.0,
        description=(
            "Expected block length in bars; null uses n^(1/3). 1.0 degenerates to an "
            "IID bootstrap, which understates uncertainty on real returns."
        ),
    )
    confidence: float = Field(default=0.95, gt=0.5, lt=1.0)
    seed: int = Field(default=42, ge=0, description="Fixed so a run reproduces exactly.")


class DeflationConfigIn(BaseModel):
    """How hard to deflate a parameter search's winning Sharpe ratio.

    The best cell of an N-cell sweep is a biased estimator by construction: search
    hard enough over pure noise and the maximum Sharpe rises with no signal
    underneath it. The Deflated Sharpe Ratio (Bailey & Lopez de Prado 2014) asks
    how high the best of N trials would have reached under the null of no skill,
    given how much Sharpe varied across the trials, and reports the probability
    the winner beats that benchmark rather than beating zero.

    An interval cannot substitute for this, which is why the sweep grid carries no
    `uncertainty` field: a band around a selected maximum has no valid frequentist
    reading.
    """

    enabled: bool = Field(
        default=True, description="Off returns the bare grid with `selection: null`."
    )
    trials_override: Optional[int] = Field(
        default=None,
        ge=2,
        description=(
            "Trials to deflate against; null uses this sweep's valid combination "
            "count. Raise it to account for searches this sweep cannot see — other "
            "strategies, other assets, earlier grids — since a DSR from one sweep is "
            "an upper bound on significance. Values below the number of combinations "
            "actually run are rejected."
        ),
    )


# ─── Backtest request ─────────────────────────────────────────────────────────

class BacktestRequest(BaseModel):
    strategy: AnyStrategy
    candles: list[CandleIn] = Field(min_length=1)
    asset_class: AssetClass = Field(
        default="equity",
        description="Engine rules for the candles: whole shares and 252 bars/yr, or fractional, long-only and 365.",
    )
    initial_cash: float = Field(default=10_000.0, gt=0)
    commission: float = Field(default=0.0, ge=0)
    slippage_pct: float = Field(default=0.0, ge=0, lt=1)
    fill_timing: Literal["close", "next_open"] = Field(
        default="next_open",
        description="close = fill at same bar's close (legacy); next_open = fill at next bar's open (realistic)",
    )
    uncertainty: BootstrapConfigIn = Field(
        default_factory=BootstrapConfigIn,
        description="Bootstrap confidence intervals on the reported metrics.",
    )


# ─── Portfolio request (multi-asset) ─────────────────────────────────────────

class DatasetSource(BaseModel):
    """Reference a CSV in the server-side data catalog by file name."""
    kind: Literal["dataset"] = "dataset"
    name: str


class InlineSource(BaseModel):
    """Carry candles inline (e.g. a CSV the user uploaded in the browser)."""
    kind: Literal["inline"] = "inline"
    candles: list[CandleIn] = Field(min_length=1)


AssetSource = Annotated[
    Union[DatasetSource, InlineSource],
    Field(discriminator="kind"),
]


class AssetIn(BaseModel):
    symbol: str = Field(min_length=1)
    weight: Optional[float] = Field(default=None, gt=0)
    source: AssetSource
    strategy: AnyStrategy
    asset_class: Optional[AssetClass] = Field(
        default=None,
        description="Defaults to the dataset's registered class, or equity for inline candles.",
    )


class RebalanceFrequencyMonthly(BaseModel):
    kind: Literal["monthly"] = "monthly"


class RebalanceFrequencyQuarterly(BaseModel):
    kind: Literal["quarterly"] = "quarterly"


class RebalanceFrequencyThreshold(BaseModel):
    kind: Literal["threshold"] = "threshold"
    threshold: float = Field(gt=0, lt=1, description="Drift threshold as a fraction (e.g. 0.05 = 5 %)")


RebalanceFrequency = Annotated[
    Union[RebalanceFrequencyMonthly, RebalanceFrequencyQuarterly, RebalanceFrequencyThreshold],
    Field(discriminator="kind"),
]


class RebalanceConfigIn(BaseModel):
    frequency: RebalanceFrequency


Objective = Literal[
    "equal_weight", "inverse_volatility", "min_variance", "risk_parity", "max_sharpe"
]

#: Objectives that need mean returns, which are far noisier to estimate than
#: covariance. Surfaced so callers can warn rather than discover it in a drawdown.
_RETURN_DEPENDENT_OBJECTIVES = {"max_sharpe"}


class OptimizerConfigIn(BaseModel):
    objective: Objective = Field(
        default="risk_parity",
        description="What to solve for. Covariance-only objectives are more stable than max_sharpe.",
    )
    shrinkage: float = Field(
        default=0.2,
        ge=0.0,
        le=1.0,
        description="Covariance shrinkage toward the diagonal. 0 = raw sample, 1 = ignore correlation.",
    )
    max_weight: Optional[float] = Field(
        default=None, gt=0.0, le=1.0, description="Per-position cap; null = uncapped"
    )
    max_iter: int = Field(default=500, gt=0, le=100_000)
    tol: float = Field(default=1e-9, gt=0)


class ManualWeightPolicy(BaseModel):
    kind: Literal["manual"] = "manual"


class StaticWeightPolicy(BaseModel):
    kind: Literal["static"] = "static"
    optimizer: OptimizerConfigIn = Field(default_factory=OptimizerConfigIn)
    warmup: int = Field(
        default=252,
        ge=2,
        description="Bars to observe before solving. The solve uses only these, so it cannot see ahead.",
    )


class DynamicWeightPolicy(BaseModel):
    kind: Literal["dynamic"] = "dynamic"
    optimizer: OptimizerConfigIn = Field(default_factory=OptimizerConfigIn)
    lookback: int = Field(
        default=252, ge=2, description="Trailing bars each re-solve sees"
    )


WeightPolicyIn = Union[ManualWeightPolicy, StaticWeightPolicy, DynamicWeightPolicy]


class PortfolioRequest(BaseModel):
    assets: list[AssetIn] = Field(min_length=1)
    initial_cash: float = Field(default=10_000.0, gt=0)
    commission: float = Field(default=0.0, ge=0)
    slippage_pct: float = Field(default=0.0, ge=0, lt=1)
    benchmark_symbol: Optional[str] = Field(default=None, description="Dataset name to use as external benchmark (e.g. 'SPY.csv')")
    rebalance: Optional[RebalanceConfigIn] = Field(default=None, description="Optional periodic or threshold rebalancing")
    weight_policy: Optional[WeightPolicyIn] = Field(
        default=None,
        discriminator="kind",
        description=(
            "How target weights are chosen. Omit (or 'manual') to use the weights on each asset. "
            "'static' solves once after a warm-up; 'dynamic' re-solves at every rebalance date."
        ),
    )
    fill_timing: Literal["close", "next_open"] = Field(
        default="next_open",
        description="close = fill at same bar's close (legacy); next_open = fill at next bar's open (realistic)",
    )
    uncertainty: BootstrapConfigIn = Field(
        default_factory=BootstrapConfigIn,
        description="Bootstrap confidence intervals on the reported metrics.",
    )


# ─── Strategy registry metadata (consumed by the UI) ─────────────────────────

# ─── Helpers ──────────────────────────────────────────────────────────────────

def _require_engine() -> None:
    if not _ENGINE_AVAILABLE:
        raise HTTPException(
            status_code=503,
            detail="backtesting_py not installed — run: cd backtesting-py && maturin develop --release",
        )


def _candles_json(candles: list[CandleIn]) -> str:
    return candles_to_json([c.model_dump() for c in candles])


def _strategy_json(strategy: BaseModel) -> str:
    return strategy.model_dump_json()


# ─── Dataset catalog ──────────────────────────────────────────────────────────
# Implemented in api.datasets; aliases kept for backward-compat within this module.

def _list_datasets() -> list[dict]:
    return _list_datasets_impl()


def _load_dataset(name: str) -> list[dict]:
    return load_dataset(name)


def _asset_class_of(asset: AssetIn) -> str:
    if asset.asset_class:
        return asset.asset_class
    if isinstance(asset.source, DatasetSource):
        return asset_registry.asset_for(asset.source.name).asset_class
    return "equity"


def _check_asset_class(strategy_type: str, asset_class: str) -> None:
    """422 when a Python strategy declares it doesn't run on this asset class."""
    if not strategy_registry.is_python_key(strategy_type):
        return
    try:
        strategy_registry.get_registry().refresh()
        allowed = strategy_registry.strategy_class(strategy_type).asset_classes
    except (strategy_registry.UnknownStrategy, strategy_registry.BrokenStrategy) as e:
        raise HTTPException(status_code=422, detail=str(e).strip("'\"")) from None
    if asset_class not in allowed:
        raise HTTPException(
            status_code=422,
            detail=f"{strategy_type} runs on {sorted(allowed)}, not {asset_class}",
        )


def _resolve_asset_candles(asset: AssetIn) -> list[dict]:
    """Resolve an asset's data source to a list of candle dicts."""
    src = asset.source
    if isinstance(src, DatasetSource):
        return _load_dataset(src.name)
    return [c.model_dump() for c in src.candles]


def _compute_bah_curve(candles: list[dict], initial_cash: float) -> list[dict]:
    """Buy-and-hold NAV series: fractional shares of initial_cash at first bar's close."""
    if not candles:
        return []
    start_price = candles[0]["close"]
    if start_price <= 0:
        return []
    shares = initial_cash / start_price
    return [{"date": c["date"], "nav": shares * c["close"]} for c in candles]


def _portfolio_json(req: PortfolioRequest) -> str:
    """Assemble the JSON the Rust engine expects: top-level envelope with assets + optional rebalance."""
    assets = []
    for a in req.assets:
        asset_class = _asset_class_of(a)
        _check_asset_class(a.strategy.type, asset_class)
        entry = {
            "symbol": a.symbol,
            "strategy": json.loads(a.strategy.model_dump_json()),
            "candles": _resolve_asset_candles(a),
            "asset_class": asset_class,
        }
        if a.weight is not None:
            entry["weight"] = a.weight
        assets.append(entry)
    envelope: dict = {"assets": assets}
    if req.rebalance is not None:
        envelope["rebalance"] = {"frequency": json.loads(req.rebalance.frequency.model_dump_json())}
    if req.weight_policy is not None:
        envelope["weight_policy"] = req.weight_policy.model_dump(mode="json")
    return json.dumps(envelope)


# ─── Endpoints ────────────────────────────────────────────────────────────────

@app.get("/health")
def health():
    return {"status": "ok", "engine": "available" if _ENGINE_AVAILABLE else "unavailable"}


@app.get("/strategies")
def list_strategies(reload: bool = False):
    """Every strategy and its parameter schema: the Rust built-ins, then the
    Python strategies in the strategies folder.

    The UI renders the strategy picker and forms from this. Python files are
    re-read when they change; `reload=1` re-imports all of them. A file that
    fails to load is listed with its traceback in `error`.
    """
    return {"strategies": strategy_registry.list_strategies(reload=reload)}


@app.post("/backtest")
async def backtest(req: BacktestRequest):
    """Run a backtest for any registered strategy.

    The `strategy.type` discriminator selects the strategy; remaining fields
    in `strategy` are its parameters.
    """
    _require_engine()
    _check_asset_class(req.strategy.type, req.asset_class)
    raw = await run_in_threadpool(
        bt.run,
        _strategy_json(req.strategy),
        _candles_json(req.candles),
        req.initial_cash,
        req.commission,
        req.slippage_pct,
        req.fill_timing,
        req.uncertainty.model_dump_json(),
        req.asset_class,
    )
    result = json.loads(raw)
    run_id = await db.save_run("backtest", req.model_dump(mode="json"), result)
    result["run_id"] = run_id
    return result


@app.get("/datasets")
def list_datasets():
    """List CSV datasets available on the server (default <repo>/data/datasets).

    Each asset in a portfolio can reference one of these by name, or supply
    inline candles instead.
    """
    return {"datasets": _list_datasets()}


@app.get("/datasets/{name}")
def get_dataset(name: str):
    """Return the candles for one named dataset.

    Used by the UI to draw the per-asset candlestick chart when an asset is
    sourced from the server catalog rather than an uploaded file.
    """
    return {"name": name, "candles": _load_dataset(name)}


@app.post("/portfolio")
async def portfolio(req: PortfolioRequest):
    """Run a multi-asset portfolio backtest.

    Capital is split across assets by (normalized) weight; each asset runs its
    own strategy. Returns the aggregate equity curve, portfolio metrics, a
    weighted buy-and-hold benchmark, and a per-asset breakdown.
    """
    _require_engine()
    # Building the envelope reads every dataset-sourced asset's CSV.
    envelope = await run_in_threadpool(_portfolio_json, req)
    raw = await run_in_threadpool(
        bt.run_portfolio,
        envelope,
        req.initial_cash,
        req.commission,
        req.slippage_pct,
        req.fill_timing,
        req.uncertainty.model_dump_json(),
    )
    result = json.loads(raw)
    if req.benchmark_symbol:
        bench_candles = await run_in_threadpool(_load_dataset, req.benchmark_symbol)
        result["external_benchmark_curve"] = _compute_bah_curve(bench_candles, req.initial_cash)
    run_id = await db.save_run("portfolio", req.model_dump(mode="json"), result)
    result["run_id"] = run_id
    return result


class OptimizeRequest(BaseModel):
    """Solve weights across a set of datasets, without running a backtest."""

    datasets: list[str] = Field(
        min_length=2, description="Dataset names, e.g. ['MSFT.csv', 'NVDA.csv']"
    )
    optimizer: OptimizerConfigIn = Field(default_factory=OptimizerConfigIn)
    lookback: Optional[int] = Field(
        default=252,
        ge=2,
        description="Trailing bars to estimate from. Null uses all available history.",
    )


@app.post("/portfolio/optimize")
def optimize_portfolio(req: OptimizeRequest):
    """Solve target weights from price history.

    This is the "what weights should I hold?" question on its own, using each
    dataset's close-to-close returns. It is a planning aid, not evidence: the
    weights are fitted to the window you chose and say nothing about the future.
    To see whether an objective actually helps, run `/portfolio` with a
    `weight_policy` — that applies the same solver without look-ahead and gives
    you a realized equity curve to judge.
    """
    _require_engine()

    by_date: list[dict[str, float]] = []
    symbols: list[str] = []
    for name in req.datasets:
        candles = _load_dataset(name)
        if len(candles) < 2:
            raise HTTPException(status_code=422, detail=f"dataset {name!r} has too few bars")
        returns: dict[str, float] = {}
        prev: float | None = None
        for c in candles:
            close = c["close"]
            if prev is not None:
                returns[c["date"]] = close / prev - 1.0 if prev else 0.0
            prev = close
        by_date.append(returns)
        symbols.append(name.rsplit(".", 1)[0])

    # Align on dates before estimating anything. Series are *not* interchangeable
    # by index: pairing one asset's 2020 with another's 2024 produces a
    # covariance between two different periods, which measures nothing. Truncating
    # to the shortest length does exactly that whenever histories differ in
    # length, and `lookback` applied per series does it whenever they differ in
    # *end* date — a stale CSV next to a freshly refreshed one, which the
    # incremental fetcher makes routine since it only refreshes symbols named by
    # a trade plan.
    common: set[str] = set(by_date[0])
    for returns in by_date[1:]:
        common &= set(returns)
    dates = sorted(common)

    # `lookback` counts back along the aligned axis, so every asset contributes
    # the same calendar window.
    if req.lookback is not None:
        dates = dates[-req.lookback:]

    if len(dates) < 2:
        raise HTTPException(
            status_code=422,
            detail=(
                "not enough overlapping history to estimate covariance: the "
                f"datasets share {len(dates)} common dated return(s)"
            ),
        )

    series = [[returns[d] for d in dates] for returns in by_date]

    solution = json.loads(
        bt.optimize_weights(json.dumps(series), req.optimizer.model_dump_json())
    )
    return {
        "symbols": symbols,
        "observations": len(dates),
        # The window actually estimated over, which is the intersection of the
        # datasets' dates and generally not any single dataset's full range.
        "window": {"start": dates[0], "end": dates[-1]},
        **solution,
        # Stated rather than implied: a max-Sharpe solve rests on mean returns,
        # which are estimated far less reliably than covariance.
        "uses_expected_returns": req.optimizer.objective in _RETURN_DEPENDENT_OBJECTIVES,
    }


# ─── Sweep request ────────────────────────────────────────────────────────────

class ParamRange(BaseModel):
    """One parameter's sweep range: start at `min`, step by `step`, up to `max`."""
    min: float
    max: float
    step: float = Field(gt=0)


class SweepRequest(BaseModel):
    dataset: str
    strategy_type: str
    param_ranges: dict[str, ParamRange] = Field(
        default_factory=dict,
        description="Ranges to sweep; parameters left out keep their defaults.",
    )
    initial_cash: float = Field(default=10_000.0, gt=0)
    commission: float = Field(default=0.0, ge=0)
    slippage_pct: float = Field(default=0.0, ge=0, lt=1)
    fill_timing: Literal["close", "next_open"] = Field(
        default="next_open",
        description="close = fill at same bar's close (legacy); next_open = fill at next bar's open (realistic)",
    )
    # No `uncertainty` field, deliberately. A confidence interval per grid cell
    # would cost cells x resamples and, worse, would present a selected maximum as
    # though the selection were free. `deflation` is the correction that applies
    # here.
    deflation: DeflationConfigIn = Field(
        default_factory=DeflationConfigIn,
        description="Multiple-testing correction on the grid's best cell.",
    )


def _expand_param_grid(strategy_type: str, param_ranges: dict[str, "ParamRange"]) -> list[dict]:
    """Expand per-parameter ranges into the flat Cartesian product of valid strategy specs."""
    range_lists: dict[str, list[float]] = {}
    for name, rng in param_ranges.items():
        vals: list[float] = []
        v = rng.min
        while v <= rng.max + rng.step * 1e-6:
            vals.append(round(v, 8))
            v += rng.step
        range_lists[name] = vals

    keys = list(range_lists.keys())
    combos = list(itertools.product(*[range_lists[k] for k in keys]))

    valid: list[dict] = []
    for combo in combos:
        params = {keys[i]: combo[i] for i in range(len(keys))}
        # Coerce whole-number floats to int so Rust's usize fields deserialize correctly.
        coerced = {k: (int(v) if isinstance(v, float) and v == int(v) else v) for k, v in params.items()}
        spec = {"type": strategy_type, **coerced}
        try:
            # Skip combos that violate the strategy's constraints. Python
            # strategies come back with their defaults filled in.
            valid.append(_validate_strategy_spec(spec))
        except Exception:
            continue
    return valid


def _validate_strategy_spec(spec: dict) -> dict:
    """The spec as it will run, or raise if it violates the strategy's constraints."""
    return json.loads(_parse_strategy(spec).model_dump_json())


@app.post("/sweep")
async def sweep(req: SweepRequest):
    """Run one strategy over a grid of parameter combinations on a single dataset.

    Returns `{results, selection}`. `results` is a list of `{ params, metrics }`
    objects — one per valid combination. Combinations that violate strategy
    constraints (e.g. short_window >= long_window) are silently skipped.

    `selection` is the Deflated Sharpe Ratio of the grid's best cell: the
    probability the winner beats what a search this size would have produced by
    luck alone. It is `null` when deflation is disabled, or when the grid is too
    small or too degenerate to deflate — a correction that cannot be computed is
    reported as absent, never as a failed sweep.
    """
    _require_engine()
    asset_class = asset_registry.asset_for(req.dataset).asset_class
    _check_asset_class(req.strategy_type, asset_class)
    candles = await run_in_threadpool(_load_dataset, req.dataset)
    grid = _expand_param_grid(req.strategy_type, req.param_ranges)
    if not grid:
        raise HTTPException(status_code=422, detail="No valid parameter combinations in the given ranges")

    # Checked here rather than left to the engine because it is a malformed
    # request, not an uncomputable correction: only this layer knows how many
    # combinations survived validation, and the two failure modes must not both
    # collapse into `selection: null`.
    override = req.deflation.trials_override
    if override is not None and override < len(grid):
        raise HTTPException(
            status_code=422,
            detail=(
                f"trials_override ({override}) is below the {len(grid)} valid combinations "
                "in this grid; deflating against fewer trials than were run would weaken "
                "the correction"
            ),
        )

    raw = await run_in_threadpool(
        bt.run_sweep,
        json.dumps(grid),
        json.dumps(candles),
        req.initial_cash,
        req.commission,
        req.slippage_pct,
        req.fill_timing,
        req.deflation.model_dump_json(),
        asset_class,
    )
    return json.loads(raw)


# ─── Walk-forward request ─────────────────────────────────────────────────────

class WalkForwardRequest(BaseModel):
    dataset: str
    strategy_type: str
    param_ranges: dict[str, ParamRange] = Field(
        default_factory=dict,
        description="Ranges to sweep; parameters left out keep their defaults.",
    )
    n_windows: int = Field(default=5, ge=2, description="Number of rolling folds (>= 2)")
    train_frac: float = Field(default=0.7, gt=0.0, lt=1.0, description="Fraction of each fold used for training")
    metric: str = Field(default="sharpe_ratio", description="Metric to optimise on the train slice")
    initial_cash: float = Field(default=10_000.0, gt=0)
    commission: float = Field(default=0.0, ge=0)
    slippage_pct: float = Field(default=0.0, ge=0, lt=1)
    fill_timing: Literal["close", "next_open"] = Field(
        default="next_open",
        description="close = fill at same bar's close (legacy); next_open = fill at next bar's open (realistic)",
    )
    uncertainty: BootstrapConfigIn = Field(
        default_factory=BootstrapConfigIn,
        description="Bootstrap confidence intervals on the reported metrics.",
    )


@app.post("/walkforward")
async def walkforward(req: WalkForwardRequest):
    """Run walk-forward validation for a strategy over a single dataset.

    Splits the dataset into `n_windows` rolling folds. For each fold the best
    parameter combination (by `metric`) is selected on the train slice and then
    evaluated on the held-out test slice. Returns one result per fold.
    """
    _require_engine()
    asset_class = asset_registry.asset_for(req.dataset).asset_class
    _check_asset_class(req.strategy_type, asset_class)
    candles = await run_in_threadpool(_load_dataset, req.dataset)
    grid = _expand_param_grid(req.strategy_type, req.param_ranges)
    if not grid:
        raise HTTPException(status_code=422, detail="No valid parameter combinations in the given ranges")

    raw = await run_in_threadpool(
        bt.run_walk_forward,
        json.dumps(grid),
        json.dumps(candles),
        req.n_windows,
        req.train_frac,
        req.metric,
        req.initial_cash,
        req.commission,
        req.slippage_pct,
        req.fill_timing,
        req.uncertainty.model_dump_json(),
        asset_class,
    )
    return json.loads(raw)


@app.get("/runs")
async def list_runs(limit: int = 50):
    """List recent backtest and portfolio runs, most recent first."""
    return {"runs": await db.list_runs(limit)}


@app.get("/runs/{run_id}")
async def get_run(run_id: int):
    """Retrieve the full config and result for a saved run."""
    run = await db.get_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")
    return run


# ─── Trading (dry-run loop) ───────────────────────────────────────────────────

class OptionsLegIn(BaseModel):
    """Trade this item's signal through long calls/puts instead of shares.

    Paper only (needs RUSTY_FINANCE_BROKER=alpaca_paper), long premium only,
    and not backtested: results shown for the item are the underlying's.
    """

    dte_min: int = Field(default=20, ge=1, description="Earliest expiry to open, in days")
    dte_max: int = Field(default=45, ge=1, description="Latest expiry to open, in days")
    moneyness_pct: float = Field(
        default=0.0, ge=0, lt=0.5,
        description="How far out of the money: strike ≈ underlying × (1 ± this)",
    )
    roll_dte: int = Field(default=7, ge=0, description="Close and replace below this many days left")

    @model_validator(mode="after")
    def _consistent(self) -> "OptionsLegIn":
        from api.options import OptionsLeg

        OptionsLeg.from_dict(self.model_dump())  # one set of rules, in api.options
        return self


class TradePlanItem(BaseModel):
    dataset: str
    strategy: AnyStrategy
    cash_allocation: float = Field(gt=0, description="Cash to allocate to this position")
    allow_short: bool = Field(
        default=False,
        description=(
            "Consent to short this item when its strategy targets below zero. Off, a "
            "short target goes flat. Never applies to crypto, which can't be shorted."
        ),
    )
    rebalance_band: Optional[float] = Field(
        default=None,
        ge=0,
        lt=1,
        description=(
            "Skip target rebalances worth at most this fraction of the allocation. "
            "Defaults to the strategy's own band, or 5% if it declares none."
        ),
    )
    options: Optional[OptionsLegIn] = Field(
        default=None,
        description="Express the signal through long options (paper only, equities only).",
    )


class TradeTickRequest(BaseModel):
    plan_id: str = Field(default="default", description="Logical plan identifier for ledger isolation")
    items: Optional[list[TradePlanItem]] = Field(
        default=None,
        description="Items to tick. Omit to use the stored plan with this plan_id.",
    )


class TradePlanRequest(BaseModel):
    plan_id: str = Field(default="default", description="Logical plan identifier")
    items: list[TradePlanItem] = Field(min_length=1)
    enabled: bool = Field(default=True, description="Whether the scheduler should run this plan")


def _plan_items_to_dicts(items: list[TradePlanItem]) -> list[dict]:
    """Normalise Pydantic plan items to the plain dicts stored and resolved elsewhere."""
    return [
        {
            "dataset": item.dataset,
            "strategy": json.loads(item.strategy.model_dump_json()),
            "cash_allocation": item.cash_allocation,
            "allow_short": item.allow_short,
            "rebalance_band": item.rebalance_band,
            "options": item.options.model_dump() if item.options else None,
        }
        for item in items
    ]


@app.post("/trade/tick")
async def trade_tick(req: TradeTickRequest):
    """Run one tick of the dry-run trading loop.

    For each plan item: loads the dataset, asks the strategy for its latest
    signal, checks the position ledger for existing exposure, and emits an
    order intent (BUY / SELL / nothing) via the configured broker. All intents are
    logged to the order_intents table and positions are updated accordingly.
    Re-posting with the same state is idempotent (no duplicate BUY while long).

    With `items` omitted, the stored plan for `plan_id` is used — the same path
    the scheduler takes.
    """
    from api.broker import get_broker
    from api import trading

    _require_engine()

    if req.items is not None:
        items = _plan_items_to_dicts(req.items)
    else:
        stored = await db.get_plan(req.plan_id)
        if stored is None:
            raise HTTPException(
                status_code=404,
                detail=f"no stored plan {req.plan_id!r} — pass items or create the plan first",
            )
        items = stored["items"]

    resolved = await run_in_threadpool(trading.resolve_items, items)
    return await trading.run_tick(req.plan_id, resolved, get_broker())


# ─── Trading plans (what the scheduler runs) ──────────────────────────────────

def _validate_plan_items(items: list[TradePlanItem]) -> None:
    """Raise for an item whose dataset is missing or can't carry its options leg.
    Reads every dataset: run it off the event loop."""
    for item in items:
        _load_dataset(item.dataset)
        if item.options and asset_registry.asset_for(item.dataset).asset_class != "equity":
            raise HTTPException(
                status_code=422, detail=f"{item.dataset}: options legs are for equities only"
            )


@app.post("/trade/plans")
async def create_trade_plan(req: TradePlanRequest):
    """Create or replace a stored trading plan.

    Datasets are validated eagerly so a plan can't be saved pointing at data
    that doesn't exist — the scheduler runs unattended and shouldn't discover
    that at 16:30.
    """
    await run_in_threadpool(_validate_plan_items, req.items)
    return await db.upsert_plan(req.plan_id, _plan_items_to_dicts(req.items), req.enabled)


@app.get("/trade/plans")
async def list_trade_plans(enabled_only: bool = False):
    return {"plans": await db.list_plans(enabled_only=enabled_only)}


@app.delete("/trade/plans/{plan_id}")
async def delete_trade_plan(plan_id: str):
    if not await db.delete_plan(plan_id):
        raise HTTPException(status_code=404, detail=f"plan not found: {plan_id!r}")
    return {"deleted": plan_id}


# ─── Risk guardrails & kill switch ────────────────────────────────────────────

class RiskLimitsRequest(BaseModel):
    plan_id: str = Field(
        default=db.GLOBAL_LIMITS,
        description="Plan these limits apply to; the default sets the global fallback",
    )
    max_position_value: Optional[float] = Field(
        default=None, gt=0, description="Max cash value of a single position (null = unlimited)"
    )
    max_daily_loss: Optional[float] = Field(
        default=None, gt=0, description="Halt new entries once realized loss today reaches this"
    )
    max_daily_orders: Optional[int] = Field(
        default=None, gt=0, description="Max orders submitted per day (runaway-loop guard)"
    )


class KillSwitchRequest(BaseModel):
    engaged: bool = Field(description="True halts all order submission")
    reason: Optional[str] = Field(default=None, description="Why it was flipped, for the audit log")


@app.get("/trade/limits")
async def get_trade_limits(plan_id: Optional[str] = None):
    """List stored limits, or the *effective* limits for one plan.

    Effective limits layer the plan's own row over the global row, which is what
    the trading loop actually enforces.
    """
    if plan_id is None:
        return {"limits": await db.list_limits()}
    from api import trading

    return {
        "plan_id": plan_id,
        "effective": await trading.resolve_plan_limits(plan_id),
        "plan": await db.get_limits_row(plan_id),
        "global": await db.get_limits_row(db.GLOBAL_LIMITS),
    }


@app.post("/trade/limits")
async def set_trade_limits(req: RiskLimitsRequest):
    """Set risk limits for a plan (or globally). Omitted fields mean 'no limit'."""
    return await db.set_limits(
        req.plan_id,
        max_position_value=req.max_position_value,
        max_daily_loss=req.max_daily_loss,
        max_daily_orders=req.max_daily_orders,
    )


@app.delete("/trade/limits/{plan_id}")
async def delete_trade_limits(plan_id: str):
    if not await db.delete_limits(plan_id):
        raise HTTPException(status_code=404, detail=f"no limits stored for: {plan_id!r}")
    return {"deleted": plan_id}


@app.get("/trade/killswitch")
async def get_trade_killswitch():
    return await db.get_kill_switch()


@app.post("/trade/killswitch")
async def set_trade_killswitch(req: KillSwitchRequest):
    """Engage or release the manual halt.

    While engaged, no order of any side reaches the broker — including exits.
    The state is stored in SQLite, so it survives an API restart: a halted
    system stays halted until a human explicitly releases it.

    Engaging it also cancels every order the venue is still working. Refusing
    new submissions alone is not a halt: a market order queued after the close
    would otherwise still fill at the next open. The switch is stored *first*,
    so a cancel call that fails still leaves the system halted.

    The cancel waits for any tick in flight. That tick re-reads the switch
    before each order, so it places nothing new once the switch is stored, but
    an order it was already submitting would land after an immediate cancel
    and stay working at the venue.
    """
    from api import trading
    from api.broker import get_broker

    state = await db.set_kill_switch(req.engaged, req.reason)
    canceled: list[str] = []
    if req.engaged:
        async with trading.tick_lock():
            canceled = await get_broker().cancel_open_orders()
    return {**state, "canceled_orders": canceled}


# ─── Scheduler ────────────────────────────────────────────────────────────────

@app.get("/trade/schedule")
async def get_trade_schedule():
    """Scheduler status: cron config, next fire time, and the last run's summary."""
    from api import scheduler as sched

    return await sched.schedule_status()


@app.post("/trade/schedule/run")
async def run_trade_schedule(refresh: Optional[bool] = None):
    """Trigger the scheduled cycle immediately (refresh bars, then tick all enabled plans).

    Pass `refresh=false` to tick against data already on disk — useful for
    testing the loop without hitting the network.
    """
    from api import scheduler as sched

    _require_engine()
    return await sched.run_all_plans(refresh=refresh)


@app.get("/trade/intents")
async def trade_intents(plan_id: str | None = None, limit: int = 50):
    """List recorded order intents, most recent first."""
    return {"intents": await db.list_intents(plan_id=plan_id, limit=limit)}


@app.get("/trade/positions")
async def trade_positions(plan_id: str | None = None):
    """List current position ledger entries."""
    return {"positions": await db.list_positions(plan_id=plan_id)}


@app.get("/trade/orders")
async def trade_orders(plan_id: str | None = None, open_only: bool = False, limit: int = 50):
    """Submitted orders and their fill state, most recent first."""
    if open_only:
        return {"orders": await db.list_open_orders(plan_id=plan_id)}
    return {"orders": await db.list_orders(plan_id=plan_id, limit=limit)}


@app.get("/trade/broker")
async def trade_broker():
    """Which broker the loop is configured to use, and how it's tuned."""
    from api.broker import broker_config, get_broker

    broker = get_broker()
    return {
        **broker_config(),
        "name": broker.name,
        "is_live": broker.is_live,
        # Whether fills are computed by us. The soak's close-based slippage is
        # circular when this is true, whatever `is_live` says.
        "simulated": broker.simulated,
        "requires_limits": broker.requires_limits,
    }


@app.get("/trade/soak")
async def trade_soak(plan_id: str | None = None):
    """Execution statistics: fill rate, rejections, realized PnL, and the gap
    between signal price and fill price in bps.

    Against the simulated brokers the slippage figure is circular: they fill at
    signal_price × (1 ± slippage), so it returns the configured constant. It
    also measures from the last bar's close, not the next_open fill the
    backtester assumes, so it leaves out the overnight gap. See
    `trading.soak_report` for details.
    """
    from api import trading

    return await trading.soak_report(plan_id)


@app.get("/trade/reconcile")
async def trade_reconcile(plan_id: str = "default"):
    """Compare broker-reported holdings against our ledger for one plan.

    Drift means our record of reality is wrong, so every decision made from it
    is suspect. Also run automatically on every tick.

    The comparison is account-wide: the venue's book against the ledger summed
    over every plan. `plan_id` is echoed for context.

    Note: DryRunBroker holds its position map in process memory, so after a
    restart it reports an empty venue and drift is expected. Use
    RUSTY_FINANCE_BROKER=paper_sim for a venue whose books survive restart.
    """
    from api.broker import get_broker
    from api import trading

    return await trading.reconcile(plan_id, get_broker())
