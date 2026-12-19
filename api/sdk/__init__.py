"""Write your own strategies in Python and run them on the Rust engine.

    from api.sdk import Strategy, Param, ind

    class SmaCross(Strategy):
        params = {"fast": Param(int, 10, min=2), "slow": Param(int, 30, min=3)}

        def on_start(self):
            self.fast, self.slow = ind.SMA(self.p.fast), ind.SMA(self.p.slow)
            self.cross = ind.CrossOver()

        def next(self, bar):
            f, s = self.fast.update(bar.close), self.slow.update(bar.close)
            self.plot("fast", f)
            self.plot("slow", s)
            c = self.cross.update(f, s)
            return 1.0 if c > 0 else 0.0 if c < 0 else None

Drop the file in `strategies/` and it appears in the UI. From a notebook or
script, `backtest(SmaCross, "AAPL.csv")` returns the same result the API does.
See docs/STRATEGY-SDK.md.
"""

from api.sdk import indicators as ind
from api.sdk.base import Bar, History, Param, Strategy
from api.sdk.helpers import backtest, sweep, walkforward

__all__ = ["Bar", "History", "Param", "Strategy", "ind", "backtest", "sweep", "walkforward"]
