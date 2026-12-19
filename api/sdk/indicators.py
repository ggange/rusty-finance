"""Streaming indicators: feed one value per bar with `.update(...)`.

Each returns None until it has enough data, then its value. `.value` holds the
latest result and `.ready` says whether it is warmed up.

The definitions match the Rust engine's built-in strategies, so a ported
strategy reproduces the built-in exactly:

* SMA and StdDev re-sum their window each bar, left to right, like the engine.
  That costs O(n) per bar instead of a running sum's O(1), but a running sum
  drifts in the last bits, and that drift is enough to move a crossover by a
  bar. Daily windows are short; exact beats fast here.
* EMA seeds with the SMA of its first `n` values, then k = 2 / (n + 1).
* RSI and ATR use Wilder smoothing, seeded with a simple average.
* StdDev is the population standard deviation, as Bollinger Bands define it.
"""

from __future__ import annotations

import math
from collections import deque
from typing import Optional


def _sum(xs) -> float:
    # Plain left-to-right accumulation. Python's built-in sum() of floats is
    # compensated since 3.12, which would not match the engine to the bit.
    total = 0.0
    for x in xs:
        total += x
    return total


class _Indicator:
    value = None

    @property
    def ready(self) -> bool:
        return self.value is not None

    def _set(self, v):
        self.value = v
        return v


def _check_period(n: int, minimum: int = 1) -> int:
    if not isinstance(n, int) or isinstance(n, bool) or n < minimum:
        raise ValueError(f"period must be an integer >= {minimum}, got {n!r}")
    return n


class SMA(_Indicator):
    """Simple moving average over `n` values."""

    def __init__(self, n: int):
        self.n = _check_period(n)
        self._buf: deque[float] = deque(maxlen=self.n)

    def update(self, x: float) -> Optional[float]:
        self._buf.append(x)
        if len(self._buf) < self.n:
            return None
        return self._set(_sum(self._buf) / self.n)


class EMA(_Indicator):
    """Exponential moving average, seeded with the SMA of the first `n` values."""

    def __init__(self, n: int):
        self.n = _check_period(n)
        self.k = 2.0 / (self.n + 1.0)
        self._seed = SMA(self.n)

    def update(self, x: float) -> Optional[float]:
        if self.value is None:
            return self._set(self._seed.update(x))
        return self._set(self.k * x + (1.0 - self.k) * self.value)


class WMA(_Indicator):
    """Linearly weighted moving average; the newest value weighs `n`."""

    def __init__(self, n: int):
        self.n = _check_period(n)
        self._buf: deque[float] = deque(maxlen=self.n)

    def update(self, x: float) -> Optional[float]:
        self._buf.append(x)
        if len(self._buf) < self.n:
            return None
        s = ws = 0.0
        for i, p in enumerate(self._buf):
            w = float(i + 1)
            s += p * w
            ws += w
        return self._set(s / ws)


class StdDev(_Indicator):
    """Population standard deviation over `n` values."""

    def __init__(self, n: int):
        self.n = _check_period(n)
        self._buf: deque[float] = deque(maxlen=self.n)

    def update(self, x: float) -> Optional[float]:
        self._buf.append(x)
        if len(self._buf) < self.n:
            return None
        m = _sum(self._buf) / self.n
        return self._set(math.sqrt(_sum((v - m) ** 2 for v in self._buf) / self.n))


class Bollinger(_Indicator):
    """Bollinger Bands: (mid, upper, lower) = SMA ± mult × population stdev."""

    def __init__(self, n: int = 20, mult: float = 2.0):
        self.n = _check_period(n, 2)
        self.mult = float(mult)
        self._buf: deque[float] = deque(maxlen=self.n)

    def update(self, x: float) -> Optional[tuple[float, float, float]]:
        self._buf.append(x)
        if len(self._buf) < self.n:
            return None
        m = _sum(self._buf) / self.n
        sd = math.sqrt(_sum((v - m) ** 2 for v in self._buf) / self.n)
        return self._set((m, m + self.mult * sd, m - self.mult * sd))


class RSI(_Indicator):
    """Wilder's RSI, 0..100. 50 when there was no movement at all."""

    def __init__(self, n: int = 14):
        self.n = _check_period(n, 2)
        self._prev: Optional[float] = None
        self._gains: list[float] = []
        self._losses: list[float] = []
        self._ag: Optional[float] = None
        self._al: Optional[float] = None

    def update(self, x: float) -> Optional[float]:
        prev, self._prev = self._prev, x
        if prev is None:
            return None
        change = x - prev
        gain, loss = (change, 0.0) if change > 0.0 else (0.0, -change)
        if self._ag is None:
            self._gains.append(gain)
            self._losses.append(loss)
            if len(self._gains) < self.n:
                return None
            self._ag = _sum(self._gains) / self.n
            self._al = _sum(self._losses) / self.n
        else:
            p = float(self.n)
            self._ag = (self._ag * (p - 1.0) + gain) / p
            self._al = (self._al * (p - 1.0) + loss) / p
        if self._al == 0.0:
            return self._set(50.0 if self._ag == 0.0 else 100.0)
        return self._set(100.0 - 100.0 / (1.0 + self._ag / self._al))


class MACD(_Indicator):
    """(macd, signal, histogram). The signal line is an EMA of the MACD line."""

    def __init__(self, fast: int = 12, slow: int = 26, signal: int = 9):
        if fast >= slow:
            raise ValueError(f"fast ({fast}) must be < slow ({slow})")
        self._fast, self._slow, self._sig = EMA(fast), EMA(slow), EMA(signal)

    def update(self, x: float) -> Optional[tuple[float, float, float]]:
        f, s = self._fast.update(x), self._slow.update(x)
        if f is None or s is None:
            return None
        line = f - s
        sig = self._sig.update(line)
        if sig is None:
            return None
        return self._set((line, sig, line - sig))


class ATR(_Indicator):
    """Wilder's Average True Range. `update(high, low, close)`."""

    def __init__(self, n: int = 14):
        self.n = _check_period(n)
        self._prev_close: Optional[float] = None
        self._trs: list[float] = []

    def update(self, high: float, low: float, close: float) -> Optional[float]:
        prev, self._prev_close = self._prev_close, close
        if prev is None:
            return None  # no prior close, so no true range yet
        tr = max(high - low, abs(high - prev), abs(low - prev))
        if self.value is None:
            self._trs.append(tr)
            if len(self._trs) < self.n:
                return None
            return self._set(_sum(self._trs) / self.n)
        return self._set((self.value * (self.n - 1) + tr) / self.n)


class Highest(_Indicator):
    """Maximum over the last `n` values."""

    def __init__(self, n: int):
        self.n = _check_period(n)
        self._buf: deque[float] = deque(maxlen=self.n)

    def update(self, x: float) -> Optional[float]:
        self._buf.append(x)
        return self._set(max(self._buf)) if len(self._buf) == self.n else None


class Lowest(_Indicator):
    """Minimum over the last `n` values."""

    def __init__(self, n: int):
        self.n = _check_period(n)
        self._buf: deque[float] = deque(maxlen=self.n)

    def update(self, x: float) -> Optional[float]:
        self._buf.append(x)
        return self._set(min(self._buf)) if len(self._buf) == self.n else None


class CrossOver:
    """Detects `a` crossing `b`. `update(a, b)` → +1 up, -1 down, 0 otherwise.

    "Crossing" means the strict relation flipped from the previous bar, with
    equality counting as the side it came from, the same rule the built-in
    crossover strategies use. The first comparable bar never fires.
    """

    def __init__(self):
        self._prev: Optional[int] = None

    def update(self, a: Optional[float], b: Optional[float]) -> int:
        if a is None or b is None:
            return 0
        rel = (a > b) - (a < b)
        prev, self._prev = self._prev, rel
        if prev is None:
            return 0
        if prev <= 0 and rel > 0:
            return 1
        if prev >= 0 and rel < 0:
            return -1
        return 0
