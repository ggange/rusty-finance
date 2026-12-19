"""Copy this file to strategies/<your_name>.py and edit it.

Files starting with "_" are skipped, so this template never shows up in the
UI. Your copy appears in the strategy picker as "py:<your_name>" as soon as
you save it, and saving again re-runs with the new code, with no restart.

The contract, in one line: `next(bar)` returns the fraction of equity you want
to hold, from -1.0 (fully short) to +1.0 (fully long), or None to keep the
current position. The engine handles sizing, whole-share or crypto-increment
rounding, costs and bookkeeping. See docs/STRATEGY-SDK.md for the full API.
"""

from api.sdk import Param, Strategy, ind


class MyStrategy(Strategy):
    # Shown in the strategy picker.
    name = "My strategy"
    description = "Long when price is above its moving average, flat otherwise."

    # Each Param becomes a form field, a validated input and a sweepable axis.
    # Read values as self.p.<name>.
    params = {
        "window": Param(int, 50, min=2, max=400, description="Moving-average window (bars)"),
    }

    # Where it may run: {"equity"}, {"crypto"} or both.
    asset_classes = {"equity", "crypto"}

    # Negative targets are refused unless this is True. Alpaca doesn't allow
    # shorting crypto, so on crypto a short target is treated as flat.
    allow_short = False

    # Ignore target changes smaller than this fraction of equity, so price
    # drift doesn't churn tiny rebalancing trades. 0.0 trades every change.
    rebalance_band = 0.0

    def on_start(self):
        # Called once, before the first bar. Build your indicators here.
        self.ma = ind.SMA(self.p.window)

    def next(self, bar):
        # bar has .date .open .high .low .close .volume. self.history holds the
        # last `lookback` bars (self.history.close[-1] == bar.close), and
        # self.position is your current target. You only ever see the past.
        ma = self.ma.update(bar.close)
        self.plot("ma", ma)  # drawn over the price chart

        if ma is None:
            return None  # still warming up: keep the current position (flat)
        return 1.0 if bar.close > ma else 0.0
