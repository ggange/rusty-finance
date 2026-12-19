# Writing your own strategy

A strategy is a Python class in a file under `strategies/`. Save the file and it
appears in the strategy picker. Save it again and the next run uses the new
code, with no restart and no recompile. It runs on the same Rust engine as the
built-ins, so the bootstrap confidence intervals, the deflated Sharpe on sweeps,
walk-forward, portfolios and the trading loop all work for it unchanged.

## Five-minute start

```bash
cp strategies/_template.py strategies/mine.py
make dev                       # or: uvicorn api.main:app --reload
```

Open the UI and pick **My strategy** under *Your strategies*. Run it, then edit
`strategies/mine.py` and run again.

```python
from api.sdk import Param, Strategy, ind


class MyStrategy(Strategy):
    name = "My strategy"
    params = {"window": Param(int, 50, min=2, max=400)}

    def on_start(self):
        self.ma = ind.SMA(self.p.window)

    def next(self, bar):
        ma = self.ma.update(bar.close)
        self.plot("ma", ma)
        if ma is None:
            return None              # warming up: keep the current position
        return 1.0 if bar.close > ma else 0.0
```

## The contract

`next(bar)` returns a **target position**: the fraction of equity to hold.

| Return | Meaning |
|---|---|
| `1.0` | Fully long |
| `0.5` | Half long |
| `0.0` | Flat |
| `-1.0` | Fully short (needs `allow_short = True`) |
| `None` | Keep the current target; trade nothing |

The engine turns the target into shares: whole shares for equities, the venue's
increment (1e-8) for crypto, after costs, never spending cash it doesn't have.
A trade that crosses zero is booked as a close (with realized PnL) plus an open.

**Returning the same number every bar rebalances every bar.** As the price
drifts, holding exactly 50% means trading a share or two most days. Either
return `None` when nothing changed, or set `rebalance_band` to ignore small
differences.

Bars arrive one at a time, in order. A strategy only ever sees bars it has
already been given, so **it cannot look ahead by construction**.

Errors are loud. An exception in `next`, a target outside [-1, 1], a non-number,
or a short target without `allow_short` stops the run and returns your traceback
(HTTP 422, shown in the UI). A failing strategy never quietly becomes one that
holds.

## Class attributes

| Attribute | Default | |
|---|---|---|
| `name` | class name | Shown in the picker |
| `description` | first docstring line | One line under the picker |
| `params` | `{}` | `{name: Param(...)}`; read as `self.p.<name>` |
| `asset_classes` | `{"equity", "crypto"}` | Where it may run; others are refused |
| `allow_short` | `False` | Negative targets allowed. On crypto they are treated as flat: Alpaca doesn't short crypto |
| `lookback` | `252` | Bars kept in `self.history` |
| `rebalance_band` | `0.0` | Skip target changes worth at most this fraction of equity |

## Inside `next`

| | |
|---|---|
| `bar` | `.date` (ISO string), `.open`, `.high`, `.low`, `.close`, `.volume` |
| `self.history` | The last `lookback` bars, including this one. `self.history.close[-1]`, `self.history[-2].high`, `len(self.history)` |
| `self.position` | The current target: your last non-`None` return |
| `self.p` | Parameter values |
| `self.plot(name, value)` | Record a value to draw over the price chart. `None`/NaN leave a gap |

## Parameters

```python
params = {
    "fast": Param(int, 10, min=2, max=200, description="Fast window (bars)"),
    "mult": Param(float, 2.0, min=0.5, max=5.0, step=0.5),
    "mode": Param("choice", "sma", choices=["sma", "ema"]),
}
```

One declaration drives input validation, the UI form and sweep bounds. Integers
accept `5.0` but not `5.5`; booleans are never numbers. A default outside its
own bounds is an error when the file loads.

Reject inconsistent combinations in `check_params`. A sweep skips them, the same
way it skips `short_window >= long_window` for the built-ins:

```python
@classmethod
def check_params(cls, p):
    if p.fast >= p.slow:
        raise ValueError("fast must be less than slow")
```

Choice params can't be swept; they keep their default in sweeps and walk-forward.

## Indicators (`ind`)

Streaming: call `.update(...)` once per bar. Each returns `None` until warmed up.
`.value` holds the latest result and `.ready` says whether it's warm.

| | Returns |
|---|---|
| `ind.SMA(n)`, `ind.EMA(n)`, `ind.WMA(n)` | float |
| `ind.StdDev(n)` | population standard deviation |
| `ind.Bollinger(n=20, mult=2.0)` | `(mid, upper, lower)` |
| `ind.RSI(n=14)` | Wilder RSI, 0–100 |
| `ind.MACD(fast=12, slow=26, signal=9)` | `(macd, signal, histogram)` |
| `ind.ATR(n=14)` | `update(high, low, close)`; Wilder ATR |
| `ind.Highest(n)`, `ind.Lowest(n)` | window max / min |
| `ind.CrossOver()` | `update(a, b)` → `+1` crossed up, `-1` crossed down, `0` |

They follow the Rust engine's definitions: EMA seeded with the SMA of its first
`n` values, Wilder smoothing, population stdev, and windows re-summed left to
right each bar so results match to the bit. `strategies/examples/sma_cross.py`
reproduces the built-in `ma_sma` trade for trade, and a test checks it.

## Examples

- `strategies/examples/sma_cross.py`: the built-in crossover ported. A reference
  for event-style strategies that return a target only when something happens.
- `strategies/examples/donchian_long_short.py`: a breakout both ways, sized by
  volatility. Fractional targets, shorting, `rebalance_band`.

## From a notebook or script

```python
from api.sdk import backtest, sweep, walkforward
from strategies.examples.sma_cross import SmaCross   # or any class you define inline

r = backtest(SmaCross, "AAPL.csv", fast=10, slow=30, commission=1.0)
r["metrics"]["sharpe_ratio"], r["metrics"]["uncertainty"]["sharpe_ratio"]

s = sweep(SmaCross, "AAPL.csv", {"fast": range(5, 30, 5), "slow": [50, 100, 200]})
s["selection"]          # deflated Sharpe of the best cell

w = walkforward(SmaCross, "AAPL.csv", {"fast": [5, 10, 20], "slow": [50, 100]}, n_windows=5)
```

`data` is a dataset name, a CSV path, or a list of candle dicts. The asset class
comes from the dataset (see below), or pass `asset_class="crypto"`. The results
are the same dicts the API returns.

## Equities and crypto

`data/datasets/_assets.json` says what each dataset is. Without an entry,
`BTC-USD.csv` (yfinance naming) is crypto traded as `BTC/USD`, and anything else
is an equity. The Alpaca data provider writes entries as it fetches.

| | Equity | Crypto |
|---|---|---|
| Quantity | whole shares | fractional, 1e-8 |
| Short | if `allow_short` | never |
| Annualization | 252 bars/year | 365 bars/year |

A portfolio holding any crypto annualizes at 365, since it is marked on every
calendar day.

## Live and paper trading

A plan item can use a Python strategy like any built-in. Each tick, the loop
asks for the strategy's latest target and trades the difference from the
holding, in whole lots. The plan item adds:

- `allow_short`: consent to short. Without it, a short target goes flat, and the
  intent records why. Never applies to crypto.
- `rebalance_band`: defaults to the strategy's own, or 5% of the allocation.
- `options`: express the target through long calls and puts instead (paper
  only; see the README).

Positions are keyed by plan, symbol and the strategy *with its parameters*.
Changing a parameter starts a new position rather than resizing the old one.

## Limitations

- Daily bars only.
- No borrow fees or margin interest on shorts. |target| ≤ 1 caps gross exposure
  at 1× equity.
- A strategy sees one symbol. Cross-asset signals (pairs) need the shared clock
  on the roadmap.
- Python strategies run per bar through the interpreter, so a large sweep is
  slower than one over a built-in. The GIL is released between bars, so the
  server stays responsive.
- Strategy files are ordinary Python running inside the server process, with its
  permissions. Run only code you trust.
