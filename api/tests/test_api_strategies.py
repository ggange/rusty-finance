"""Python plugin strategies through the HTTP API."""

import textwrap
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

pytest.importorskip("backtesting_py")

from api import strategy_registry as sr
from api.main import app

client = TestClient(app, raise_server_exceptions=False)
REPO = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _db(tmp_path, monkeypatch):
    monkeypatch.setenv("RUSTY_FINANCE_DB", str(tmp_path / "t.db"))


@pytest.fixture
def strategies(tmp_path):
    """A strategies dir holding the repo's examples plus whatever a test writes."""
    root = tmp_path / "strategies"
    (root / "examples").mkdir(parents=True)
    for f in (REPO / "strategies" / "examples").glob("*.py"):
        (root / "examples" / f.name).write_text(f.read_text())
    with sr.use_registry(sr.Registry(root)):
        yield root


def write(root: Path, name: str, src: str) -> None:
    (root / name).write_text(textwrap.dedent(src))


def aapl():
    from api.datasets import load_dataset
    return load_dataset("AAPL.csv")


def test_strategies_lists_python_strategies_after_the_builtins(strategies):
    metas = client.get("/strategies").json()["strategies"]
    sources = [m["source"] for m in metas]
    assert sources.index("python") > max(i for i, s in enumerate(sources) if s == "builtin")
    sma = next(m for m in metas if m["type"] == "py:examples.sma_cross")
    assert [p["name"] for p in sma["params"]] == ["fast", "slow"]


def test_a_new_file_appears_without_a_restart_and_reload_forces_it(strategies):
    write(strategies, "fresh.py", """
        from api.sdk import Strategy
        class Fresh(Strategy):
            def next(self, bar):
                return 1.0
    """)
    types = {m["type"] for m in client.get("/strategies?reload=1").json()["strategies"]}
    assert "py:fresh" in types


def test_backtest_a_python_strategy(strategies):
    resp = client.post("/backtest", json={
        "strategy": {"type": "py:examples.sma_cross", "fast": 10, "slow": 30},
        "candles": aapl(),
    })
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["trades"] and "fast" in body["plots"] and body["exposure"]
    assert body["metrics"]["uncertainty"] is not None


def test_python_strategy_params_are_validated(strategies):
    for bad in ({"fast": 30, "slow": 10}, {"fast": "x"}, {"nope": 1}):
        resp = client.post("/backtest", json={
            "strategy": {"type": "py:examples.sma_cross", **bad}, "candles": aapl(),
        })
        assert resp.status_code == 422, bad


def test_unknown_python_strategy_is_422(strategies):
    resp = client.post("/backtest", json={"strategy": {"type": "py:missing"}, "candles": aapl()})
    assert resp.status_code == 422
    assert "unknown strategy" in resp.text


def test_a_strategy_that_raises_returns_422_with_the_users_traceback(strategies):
    write(strategies, "buggy.py", """
        from api.sdk import Strategy
        class Buggy(Strategy):
            def next(self, bar):
                if len(self.history) > 10:
                    return 1 / 0
                return None
    """)
    resp = client.post("/backtest", json={"strategy": {"type": "py:buggy"}, "candles": aapl()})
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert "division by zero" in detail["message"]
    assert "buggy.py" in detail["traceback"] and "return 1 / 0" in detail["traceback"]


def test_sweep_a_python_strategy(strategies):
    resp = client.post("/sweep", json={
        "dataset": "AAPL.csv",
        "strategy_type": "py:examples.sma_cross",
        "param_ranges": {"fast": {"min": 5, "max": 15, "step": 5}, "slow": {"min": 20, "max": 40, "step": 10}},
    })
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert len(body["results"]) == 9
    assert body["selection"] is not None


def test_walkforward_a_python_strategy(strategies):
    resp = client.post("/walkforward", json={
        "dataset": "AAPL.csv",
        "strategy_type": "py:examples.sma_cross",
        "param_ranges": {"fast": {"min": 5, "max": 10, "step": 5}, "slow": {"min": 20, "max": 40, "step": 20}},
        "n_windows": 3,
    })
    assert resp.status_code == 200, resp.text
    assert len(resp.json()["folds"]) == 3


def test_portfolio_mixes_builtin_and_python_strategies(strategies):
    resp = client.post("/portfolio", json={"assets": [
        {"symbol": "AAPL", "source": {"kind": "dataset", "name": "AAPL.csv"},
         "strategy": {"type": "py:examples.sma_cross", "fast": 10, "slow": 30}},
        {"symbol": "MSFT", "source": {"kind": "dataset", "name": "MSFT.csv"},
         "strategy": {"type": "rsi", "period": 14}},
    ]})
    assert resp.status_code == 200, resp.text
    a, m = resp.json()["assets"]
    # The Python asset carries its plot series for the price chart; the
    # built-in has none. Both carry exposure.
    assert set(a["plots"]) == {"fast", "slow"}
    assert "plots" not in m
    assert a["exposure"] and m["exposure"]


def test_a_strategy_restricted_to_crypto_is_refused_on_an_equity(strategies):
    write(strategies, "cryptoonly.py", """
        from api.sdk import Strategy
        class CryptoOnly(Strategy):
            asset_classes = {"crypto"}
            def next(self, bar):
                return 1.0
    """)
    resp = client.post("/sweep", json={
        "dataset": "AAPL.csv", "strategy_type": "py:cryptoonly",
        "param_ranges": {},
    })
    assert resp.status_code == 422
    assert "crypto" in resp.text


def test_a_python_strategy_without_params_can_still_be_swept(strategies):
    write(strategies, "noparams.py", """
        from api.sdk import Strategy
        class NoParams(Strategy):
            def next(self, bar):
                return 1.0 if len(self.history) == 5 else None
    """)
    resp = client.post("/sweep", json={
        "dataset": "AAPL.csv", "strategy_type": "py:noparams", "param_ranges": {},
    })
    assert resp.status_code == 200, resp.text
    assert len(resp.json()["results"]) == 1


def test_backtest_with_inline_candles_can_declare_crypto(strategies):
    candles = [dict(c, open=c["open"] * 300, close=c["close"] * 300) for c in aapl()[:60]]
    resp = client.post("/backtest", json={
        "strategy": {"type": "py:examples.sma_cross", "fast": 3, "slow": 10},
        "candles": candles, "asset_class": "crypto", "initial_cash": 1000,
    })
    assert resp.status_code == 200, resp.text
    qtys = [t["qty"] for t in resp.json()["trades"]]
    assert qtys and any(q != int(q) for q in qtys)
