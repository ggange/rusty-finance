"""The built-in SMA crossover, written as a Python strategy.

It reproduces the Rust `ma_sma` strategy bar for bar (a test proves it), so
it's a working reference for porting an event-style strategy: emit a target
only on the bar something happens, and return None in between.
"""

from api.sdk import Param, Strategy, ind


class SmaCross(Strategy):
    name = "SMA cross (Python)"
    description = "Long on a fast-over-slow SMA cross, flat on the cross back."
    params = {
        "fast": Param(int, 5, min=1, max=200, description="Fast SMA window (bars)"),
        "slow": Param(int, 20, min=2, max=400, description="Slow SMA window (bars)"),
    }

    @classmethod
    def check_params(cls, p):
        if p.fast >= p.slow:
            raise ValueError("fast must be less than slow")

    def on_start(self):
        self.fast = ind.SMA(self.p.fast)
        self.slow = ind.SMA(self.p.slow)
        self.cross = ind.CrossOver()

    def next(self, bar):
        f = self.fast.update(bar.close)
        s = self.slow.update(bar.close)
        self.plot("fast", f)
        self.plot("slow", s)
        crossed = self.cross.update(f, s)
        if crossed > 0:
            return 1.0
        if crossed < 0:
            return 0.0
        return None
