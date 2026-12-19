"""The strategy base class and parameter declarations.

A strategy is a class with a `next(bar)` method that returns a **target
position**: the fraction of equity to hold, from -1.0 (fully short) through 0.0
(flat) to +1.0 (fully long). Returning `None` keeps the current target. The
engine does the sizing, rounding to whole shares or crypto increments, costs and
bookkeeping; the strategy only decides how much exposure it wants.

The engine hands bars over one at a time, in order. A strategy can only see
what it has been given, so it cannot look ahead by construction.
"""

from __future__ import annotations

import json
import math
from collections import deque
from types import SimpleNamespace
from typing import Any, ClassVar, NamedTuple, Optional, Sequence

# ─── Bars and history ────────────────────────────────────────────────────────


class Bar(NamedTuple):
    """One daily bar. `date` is an ISO date string (YYYY-MM-DD)."""

    date: str
    open: float
    high: float
    low: float
    close: float
    volume: int


class History:
    """The last `lookback` bars, oldest first, with column views.

    `history.close[-1]` is the latest close, `history[-2]` the previous Bar.
    The columns are deques, so indexing from either end is O(1); treat them as
    read-only.
    """

    _FIELDS = ("date", "open", "high", "low", "close", "volume")

    def __init__(self, lookback: int):
        self._bars: deque[Bar] = deque(maxlen=lookback)
        for f in self._FIELDS:
            setattr(self, f, deque(maxlen=lookback))

    def _append(self, bar: Bar) -> None:
        self._bars.append(bar)
        for f in self._FIELDS:
            getattr(self, f).append(getattr(bar, f))

    def __len__(self) -> int:
        return len(self._bars)

    def __getitem__(self, i: int) -> Bar:
        return self._bars[i]

    def __iter__(self):
        return iter(self._bars)


# ─── Parameters ──────────────────────────────────────────────────────────────

_TYPE_NAMES = {int: "integer", float: "number", "choice": "choice"}


class Param:
    """One tunable parameter.

    The same declaration validates a run's inputs, renders the UI form and
    bounds a sweep, so there's one place to say what a parameter is.

        Param(int, 20, min=2, max=200, description="Lookback (bars)")
        Param(float, 2.0, min=0.5, max=5.0, step=0.5)
        Param("choice", "sma", choices=["sma", "ema"])
    """

    def __init__(
        self,
        kind: Any,
        default: Any,
        *,
        min: Optional[float] = None,
        max: Optional[float] = None,
        step: Optional[float] = None,
        choices: Optional[Sequence[Any]] = None,
        description: str = "",
    ):
        if kind not in _TYPE_NAMES:
            raise ValueError(f"Param kind must be int, float or 'choice', got {kind!r}")
        if kind == "choice" and not choices:
            raise ValueError("a 'choice' Param needs choices=[...]")
        self.kind = kind
        self.min, self.max, self.step = min, max, step
        self.choices = list(choices) if choices else None
        self.description = description
        self.default = self.coerce(default)  # a bad default is a definition error

    def coerce(self, value: Any) -> Any:
        """Return `value` as this parameter's type, or raise ValueError."""
        if self.kind == "choice":
            if value not in self.choices:
                raise ValueError(f"must be one of {self.choices}, got {value!r}")
            return value
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"must be a number, got {value!r}")
        if self.kind is int:
            if isinstance(value, float) and not value.is_integer():
                raise ValueError(f"must be an integer, got {value}")
            value = int(value)
        else:
            value = float(value)
            if not math.isfinite(value):
                raise ValueError("must be finite")
        if self.min is not None and value < self.min:
            raise ValueError(f"must be >= {self.min}, got {value}")
        if self.max is not None and value > self.max:
            raise ValueError(f"must be <= {self.max}, got {value}")
        return value

    def to_meta(self, name: str) -> dict:
        """The parameter as the UI's strategy registry describes it."""
        meta: dict = {"name": name, "type": _TYPE_NAMES[self.kind], "default": self.default}
        for key in ("min", "max", "step", "choices"):
            if getattr(self, key) is not None:
                meta[key] = getattr(self, key)
        if self.description:
            meta["description"] = self.description
        return meta


# ─── Strategy ────────────────────────────────────────────────────────────────


class Strategy:
    """Subclass this. Override `next`, and optionally `on_start`.

    Class attributes:
        name           Display name (defaults to the class name).
        description    One line for the strategy picker.
        params         {name: Param(...)}; values arrive as `self.p.<name>`.
        asset_classes  Which data it may run on: {"equity"}, {"crypto"} or both.
        allow_short    Whether negative targets are allowed. Off by default, so
                       a sign error can't quietly open a short.
        lookback       How many bars `self.history` keeps.
        rebalance_band Ignore target changes smaller than this fraction of
                       equity, so price drift doesn't churn small orders.
                       0.0 rebalances on every change.

    Inside `next(bar)`:
        self.p          Parameter values.
        self.history    The last `lookback` bars, including this one.
        self.position   The current target, i.e. the last non-None return.
        self.plot(n, v) Record a value to overlay on the price chart.
    """

    name: ClassVar[str] = ""
    description: ClassVar[str] = ""
    params: ClassVar[dict[str, Param]] = {}
    asset_classes: ClassVar[frozenset[str] | set[str]] = frozenset({"equity", "crypto"})
    allow_short: ClassVar[bool] = False
    lookback: ClassVar[int] = 252
    rebalance_band: ClassVar[float] = 0.0

    def __init__(self, **params: Any):
        self.p = SimpleNamespace(**self.validate_params(params))
        self.history = History(self.lookback)
        self.position = 0.0
        self._plots: dict[str, list[dict]] = {}
        self._date: Optional[str] = None
        self.on_start()

    # ── Hooks ────────────────────────────────────────────────────────────

    def on_start(self) -> None:
        """Called once before the first bar. Create indicators here."""

    def next(self, bar: Bar) -> Optional[float]:
        """Return the target position for this bar, or None to keep it."""
        raise NotImplementedError(f"{type(self).__name__} must implement next(bar)")

    @classmethod
    def check_params(cls, p: SimpleNamespace) -> None:
        """Override to reject inconsistent combinations, e.g. fast >= slow.

        Raise ValueError. A sweep skips combinations that fail here, the same
        way it skips invalid built-in combinations.
        """

    # ── Helpers ──────────────────────────────────────────────────────────

    def plot(self, name: str, value: Optional[float]) -> None:
        """Record `value` for this bar under `name`. None or NaN leaves a gap."""
        series = self._plots.setdefault(name, [])
        if value is None or not math.isfinite(float(value)):
            return
        point = {"date": self._date, "value": float(value)}
        if series and series[-1]["date"] == self._date:
            series[-1] = point  # plotted twice on one bar: the last value wins
        else:
            series.append(point)

    @classmethod
    def validate_params(cls, params: dict) -> dict:
        """Fill defaults, coerce and bound-check `params`; raise ValueError."""
        unknown = set(params) - set(cls.params)
        if unknown:
            raise ValueError(
                f"unknown parameter(s) {sorted(unknown)} for {cls.display_name()}; "
                f"expected {sorted(cls.params)}"
            )
        values = {}
        for key, spec in cls.params.items():
            raw = params.get(key, spec.default)
            try:
                values[key] = spec.coerce(raw)
            except ValueError as e:
                raise ValueError(f"{key}: {e}") from None
        cls.check_params(SimpleNamespace(**values))
        return values

    @classmethod
    def display_name(cls) -> str:
        return cls.name or cls.__name__

    # ── Engine interface (called by the Rust bridge) ──────────────────────

    def _on_bar(self, date, open_, high, low, close, volume) -> Optional[float]:
        bar = Bar(date, open_, high, low, close, volume)
        self._date = date
        self.history._append(bar)
        out = self.next(bar)
        if out is None:
            return None
        if isinstance(out, bool) or not isinstance(out, (int, float)):
            raise TypeError(
                f"{self.display_name()}.next() returned {type(out).__name__} on {date}; "
                "return a float in [-1, 1] or None"
            )
        target = float(out)
        if not math.isfinite(target) or not -1.0 <= target <= 1.0:
            raise ValueError(
                f"{self.display_name()}.next() returned {target} on {date}; "
                "targets must be within [-1, 1]"
            )
        if target < 0.0 and not self.allow_short:
            raise ValueError(
                f"{self.display_name()}.next() returned a short target ({target}) on {date}, "
                "but the strategy doesn't set allow_short = True"
            )
        self.position = target + 0.0  # normalize -0.0
        return self.position

    def _plots_json(self) -> str:
        return json.dumps(self._plots)
