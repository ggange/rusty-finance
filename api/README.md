# api

FastAPI server over the Rust backtesting engine, plus the trading loop.

## Setup

```bash
# 1. Build and install the Rust extension into your active virtualenv
cd ../backtesting-py && maturin develop --release

# 2. Install API dependencies (add the yfinance extra for the default data provider)
cd ../api && pip install -e ".[dev]"
```

## Running the Server

```bash
uvicorn api.main:app --reload     # or `make dev` from the repo root, which loads .env
# Server starts at http://localhost:8000
# Interactive docs: http://localhost:8000/docs
```

Run **one** process. The trading tick is serialized with an in-process lock,
and each worker would also start its own scheduler, so `--workers > 1` would
tick every plan several times.

## Endpoints

The OpenAPI docs at `/docs` are the reference. In outline:

| | |
|---|---|
| `GET /health` | Engine availability |
| `GET /strategies?reload=1` | Built-in and Python strategies with their params; broken files carry `error` |
| `POST /backtest`, `/portfolio`, `/sweep`, `/walkforward` | Research runs |
| `POST /portfolio/optimize` | Weight solving on its own |
| `GET /datasets`, `/datasets/{name}`, `/runs`, `/runs/{id}` | Data and saved runs |
| `/trade/plans`, `/trade/tick`, `/trade/schedule[/run]` | Plans and ticking |
| `/trade/limits`, `/trade/killswitch` | Risk guardrails |
| `/trade/positions`, `/trade/orders`, `/trade/intents`, `/trade/reconcile`, `/trade/soak`, `/trade/broker` | State and monitoring |

A strategy is either a built-in (`{"type": "rsi", "period": 14}`) or a Python
strategy from `strategies/` (`{"type": "py:examples.sma_cross", "fast": 10}`);
see [docs/STRATEGY-SDK.md](../docs/STRATEGY-SDK.md). Requests take an
`asset_class` (`equity` or `crypto`), taken from the dataset when omitted for
portfolios and plans. An exception inside a Python strategy returns `422` with
`{"detail": {"message", "traceback"}}`.

`503` if `backtesting_py` is not installed; `422` for invalid request bodies.

## Modules

| | |
|---|---|
| `main.py` | Routes and request models |
| `strategy_registry.py`, `sdk/` | Python strategy discovery, reload, and the SDK strategies import |
| `assets.py` | Dataset → symbol, asset class, lot rule (`data/datasets/_assets.json`) |
| `trading.py`, `risk.py`, `broker.py`, `db.py` | The loop: decide, risk-check, write ahead, submit, book |
| `options.py` | Contract selection and orders for an options leg |
| `alpaca.py` | Alpaca paper broker and data provider (paper host hard-coded) |
| `marketdata.py` | Fetching and incremental refresh (yfinance or Alpaca) |
| `scheduler.py` | Equity (16:30 ET), options (09:35 ET) and crypto (00:05 UTC) jobs |

## Running Tests

```bash
pytest tests/
```

Tests that require the native extension are auto-skipped if it is not
installed. The Alpaca tests run against `httpx.MockTransport` and never touch
the network.
