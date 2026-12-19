"""Donchian breakout, long and short, sized by volatility.

Goes long when the close breaks the prior `entry`-bar high and short when it
breaks the prior low, then exits when price retraces through the shorter
`exit`-bar channel. The position size scales inversely with recent volatility
so each trade risks roughly the same: a fractional target, which the built-in
all-in/all-out strategies can't express.

On crypto, where shorting isn't available, the short leg becomes flat.
"""

import math

from api.sdk import Param, Strategy, ind


class DonchianLongShort(Strategy):
    name = "Donchian breakout (long/short)"
    description = "Channel breakout both ways, volatility-targeted size."
    allow_short = True
    rebalance_band = 0.05
    params = {
        "entry": Param(int, 55, min=5, max=300, description="Breakout channel (bars)"),
        "exit": Param(int, 20, min=2, max=300, description="Exit channel (bars)"),
        "target_vol": Param(float, 0.15, min=0.02, max=1.0, step=0.01,
                            description="Annualized volatility to size for"),
    }

    @classmethod
    def check_params(cls, p):
        if p.exit >= p.entry:
            raise ValueError("exit must be shorter than entry")

    def on_start(self):
        # Channels over the *previous* bars: today's bar can't break a channel
        # that already includes it.
        self.hi, self.lo = ind.Highest(self.p.entry), ind.Lowest(self.p.entry)
        self.exit_hi, self.exit_lo = ind.Highest(self.p.exit), ind.Lowest(self.p.exit)
        self.vol = ind.StdDev(20)
        self.prev_close = None
        self.levels = None  # yesterday's channels
        self.side = 0

    def next(self, bar):
        ret = None if self.prev_close is None else math.log(bar.close / self.prev_close)
        self.prev_close = bar.close
        daily_vol = self.vol.update(ret) if ret is not None else None

        levels, self.levels = self.levels, (
            self.hi.update(bar.high), self.lo.update(bar.low),
            self.exit_hi.update(bar.high), self.exit_lo.update(bar.low),
        )
        if levels is None or None in levels or not daily_vol:
            return None
        hi, lo, exit_hi, exit_lo = levels
        self.plot("upper", hi)
        self.plot("lower", lo)

        if self.side == 0 and bar.close > hi:
            self.side = 1
        elif self.side == 0 and bar.close < lo:
            self.side = -1
        elif self.side == 1 and bar.close < exit_lo:
            self.side = 0
        elif self.side == -1 and bar.close > exit_hi:
            self.side = 0

        size = min(1.0, self.p.target_vol / (daily_vol * math.sqrt(252)))
        return self.side * size
